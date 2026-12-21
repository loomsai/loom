import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LinkResult, UpstreamChange, UpstreamEntry } from "../api/upstream";
import { ApiError } from "./errors";

const countDependents = vi.fn();
vi.mock("../api/upstream", async (actual) => ({
  ...(await actual<typeof import("../api/upstream")>()),
  countDependents: (...args: unknown[]) => countDependents(...args),
}));
const knownUpstreamEdges = vi.fn();
vi.mock("./sharedReads", async (actual) => ({
  ...(await actual<typeof import("./sharedReads")>()),
  knownUpstreamEdges: (...args: unknown[]) => knownUpstreamEdges(...args),
}));

const U = await import("./upstream");

const change = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "assumption/pg",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "revised",
  changed_at: "2026-12-12 14:05:00",
  changed_by: "human:bob",
  successor: null,
  since: "2026-12-03 09:00:00",
  version_then: "100",
  version_then_at: "2026-12-03 09:00:00",
  version_then_by: "human:alice",
  version_now: "200",
  also_settles_other_writers: 0,
  keep_call: {
    op: "memory.link",
    arguments: {
      namespace: "ns",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      relation: "depends_on",
      reaffirm: true,
    },
  },
  ...over,
});

const entry = (ref: string, over: Partial<UpstreamChange> = {}, target = `decisions/${ref}`): UpstreamEntry => ({
  kind: "upstream_changed",
  target_key: target,
  ref,
  agent: "a",
  user_id: "-",
  session_id: "-",
  upstream: change(over),
  upstream_changed_rows: 1,
  upstream_dependents_flagged: 3,
});

const successor = { key: "assumption/pg2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" };

describe("upstream words", () => {
  it("words a group header by its change, naming no writer for a retirement or an expiry", () => {
    expect(`assumption/pg${U.changePhrase(change())}${U.restsOnIt(12, false)}`).toBe(
      "assumption/pg was revised on 12 Dec by bob; 12 memories rest on it",
    );
    expect(U.changePhrase(change({ change: "expired", changed_by: null }))).toBe(" stopped being valid on 12 Dec");
    expect(U.changePhrase(change({ change: "retired", changed_by: null }))).toBe(" was retired on 12 Dec");
    expect(U.restsOnIt(1, false)).toBe("; 1 memory rests on it");
    expect(U.restsOnIt(100, true)).toBe("; at least 100 memories rest on it");
    expect(U.rowsChanged(2)).toBe(" (2 rows at this key changed)");
  });

  it("words a refuted, a set-aside and an unknown change kind, and offers no Compare for them", () => {
    expect(
      U.changePhrase(change({ change: "refuted", changed_at: "2026-12-14 10:00:00", changed_by: "human:alice" })),
    ).toBe(" was refuted on 14 Dec by alice");
    expect(U.changePhrase(change({ change: "set_aside", changed_at: "2026-12-15 10:00:00", changed_by: null }))).toBe(
      " was set aside on 15 Dec",
    );
    // A kind a later server sends reads as words, never as an identifier.
    expect(U.changePhrase(change({ change: "a_new_kind", changed_at: "2026-12-03 10:00:00", changed_by: null }))).toBe(
      " was a new kind on 3 Dec",
    );
    expect(U.editLine([change({ change: "set_aside" })])).toBe(
      "This memory rests on assumption/pg (set aside 12 Dec). Saving a change settles that note too.",
    );
    // The upstream is still there: the confirm promises no flag on a later write.
    const still = U.confirmOf("still", change({ change: "refuted", changed_by: "human:alice" }), 1, U.rowReach(0));
    expect(still.message).toBe(
      "assumption/pg was refuted on 12 Dec. Does this memory still hold? This settles the note on every row at this key: 1 row, 0 of them written by others. Their text is not marked verified.",
    );
    // An upstream that left can come back, so its confirm keeps the flag promise.
    for (const kind of ["superseded", "retired"])
      expect(U.confirmOf("still", change({ change: kind, changed_by: null }), 1, U.rowReach(0)).message).toContain(
        " If it is written again, they will be flagged.",
      );
    for (const kind of ["refuted", "set_aside", "reinstated", "a_new_kind", "expired"])
      expect(U.comparable(kind)).toBe(false);
    for (const kind of ["revised", "superseded", "retired"]) expect(U.comparable(kind)).toBe(true);
  });

  // Fails if a premise that holds again reads as an identifier, or its keep confirm promises
  // the row back instead of keeping it set aside.
  it("words a premise that holds again, and asks before keeping its memories set aside", () => {
    const back = change({ key: "hyp:x", change: "reinstated", changed_at: "2026-12-16 10:00:00" });
    expect(U.changePhrase({ ...back, changed_by: "human:alice" })).toBe(" was reinstated on 16 Dec by alice");
    expect(U.confirmOf("keepAside", back, 1, U.rowReach(0))).toEqual({
      title: "Keep set aside?",
      message:
        "hyp:x holds again since 16 Dec. This memory stays set aside. This settles the note on every row at this key: 1 row, 0 of them written by others. Their text is not marked verified.",
      confirmLabel: "Keep set aside",
    });
    expect(U.confirmOf("keepAside", back, 3, { rows: 4, others: 1 }).message).toBe(
      "hyp:x holds again since 16 Dec. These 3 memories stay set aside. This settles the note on every row at these keys: 4 rows, 1 of them written by others. Their text is not marked verified.",
    );
    expect(U.rowNames.keepSetAside("dec:y", "hyp:x")).toBe("Keep set aside: dec:y, upstream hyp:x");
    expect(U.rowNames.restore("dec:y", "hyp:x")).toBe("Restore: dec:y, upstream hyp:x");
    expect(U.lineNames.keepSetAside("hyp:x")).toBe("Keep set aside, upstream hyp:x");
    expect(U.lineNames.restore("hyp:x")).toBe("Restore, upstream hyp:x");
  });

  it("says how much of the list shows, at least when capped", () => {
    expect(U.firstLine(3, 12, false)).toBe("3 of 12 changed upstreams, newest change first");
    expect(U.firstLine(1, 1, false)).toBe("1 of 1 changed upstream, newest change first");
    expect(U.firstLine(3, 12, true)).toBe("3 of at least 12 changed upstreams, newest change first");
    expect(U.oneUpstreamLine(100, 993, false)).toBe(": 100 of 993 memories");
    expect(U.showOnly(100, 993, false)).toBe("Show only this upstream (100 of 993)");
    expect(U.showOnly(100, 993, true)).toBe("Show only this upstream (100 of at least 993)");
  });

  it("labels a version step by date and writer, with the time when two steps share both", () => {
    const steps = U.groupEntries([
      entry("m1"),
      entry("m2", { version_then: "150", version_then_at: "2026-12-03 15:30:00" }),
    ])[0].steps;
    expect(U.stepsNeedTime(steps)).toBe(true);
    expect(U.stepLabel(steps[0], false)).toBe("Stood behind the text of 3 Dec by alice · 1 memory");
    expect(U.stepLabel(steps[1], true)).toBe("Stood behind the text of 3 Dec 15:30 UTC by alice · 1 memory");
    expect(U.revisedSides(change())).toEqual(["the text of 3 Dec by alice", "the text of 12 Dec by bob"]);
  });

  // Fails if a reinstated row shares a step with a refuted one, whose settles differ, or if a
  // state change's step claims its rows stood behind no live text.
  it("steps a reinstated change apart, and labels a state change's step by its count alone", () => {
    const noText = { version_then: null, version_then_at: null, version_then_by: null };
    const steps = U.groupEntries([
      entry("m1", { ...noText, change: "reinstated" }),
      entry("m2", { ...noText, change: "refuted" }),
      entry("m3", { ...noText, change: "set_aside" }),
      entry("m4", noText),
    ])[0].steps;
    expect(steps.map((s) => [s.reinstated, s.entries.map((e) => e.ref)])).toEqual([
      [true, ["m1"]],
      [false, ["m2", "m3", "m4"]],
    ]);
    expect(U.stepsNeedTime(steps)).toBe(false);
    expect(U.stepLabel(steps[0], false)).toBe("1 memory");
    expect(U.stepLabel(steps[1], false)).toBe("3 memories");
    const notLive = U.groupEntries([entry("m5", noText)])[0].steps[0];
    expect(U.stepLabel(notLive, false)).toBe("Stood behind no live text at this key · 1 memory");
  });

  // Fails when two revisions of one day by one writer read the same: each then names its time.
  it("tells a revision's two texts of one day apart by their times", () => {
    const sameDay = change({
      version_then_at: "2026-12-17 09:05:00",
      version_then_by: "human:wes",
      changed_at: "2026-12-17 14:32:00",
      changed_by: "human:wes",
    });
    expect(U.revisedSides(sameDay)).toEqual([
      "the text of 17 Dec 09:05 UTC by wes",
      "the text of 17 Dec 14:32 UTC by wes",
    ]);
    expect(U.confirmOf("still", sameDay, 1, { rows: 1, others: 0 }).message).toContain(
      "changed from the text of 17 Dec 09:05 UTC by wes to the text of 17 Dec 14:32 UTC by wes.",
    );
  });

  it("names each action with the row's key and the upstream", () => {
    expect(U.rowNames.stillHolds("sre/program/x", "sre/pr-review/y")).toBe(
      "Still holds after this change: sre/program/x, upstream sre/pr-review/y",
    );
    expect(U.rowNames.restOnInstead("sre/program/x", "sre/pr-review/z")).toBe(
      "Rest on sre/pr-review/z instead: sre/program/x",
    );
    expect(U.rowNames.noLongerRestsOn("sre/program/x", "sre/pr-review/y")).toBe(
      "No longer rests on sre/pr-review/y: sre/program/x",
    );
    expect(U.lineNames.restOnInstead("assumption/x2", "assumption/x")).toBe(
      "Rest on assumption/x2 instead of assumption/x",
    );
    expect(U.forThese(U.STILL_HOLDS, 4)).toBe("Still holds after this change, for these 4");
    // A button prints the key cut to 40 characters; its accessible name holds it whole.
    expect(U.restOnInstead("k".repeat(60)).length).toBeLessThan(60);
  });

  it("asks what changed before a settle over several rows", () => {
    expect(U.confirmOf("still", change(), 3, { rows: 5, others: 2 }).message).toBe(
      "assumption/pg changed from the text of 3 Dec by alice to the text of 12 Dec by bob. Do these 3 memories still hold? This settles the note on every row at these keys: 5 rows, 2 of them written by others. Their text is not marked verified.",
    );
    const replaced = change({ change: "superseded", successor });
    expect(U.confirmOf("repoint", replaced, 3, { rows: 3, others: 0 }).message).toBe(
      "assumption/pg was replaced by assumption/pg2 on 12 Dec. Do these 3 memories still hold? All 3 rows at these keys, 0 of them written by others, will rest on assumption/pg2 from now on, and their notes are settled. Their text is not marked verified.",
    );
    expect(U.confirmOf("keep", replaced, 1, U.rowReach(0)).message).toContain(
      "assumption/pg will not change again, so these memories stop being watched for it.",
    );
    expect(
      U.confirmOf("still", change({ change: "expired", changed_by: null }), 2, { rows: 2, others: 0 }).message,
    ).toBe(
      "assumption/pg stopped being valid on 12 Dec. Do these 2 memories still hold? If it is written again, they will be flagged. This settles the note on every row at these keys: 2 rows, 0 of them written by others. Their text is not marked verified.",
    );
    expect(U.confirmOf("remove", change({ change: "retired" }), 1, U.rowReach(1)).title).toBe(
      "No longer rests on assumption/pg?",
    );
  });

  it("reports a run and each refusal", () => {
    expect(U.progressLine("still", 4, 12)).toBe("4 of 12 re-affirmed");
    expect(U.progressLine("remove", 1, 2)).toBe("1 of 2 removed");
    expect(U.progressLine("aside", 4, 12)).toBe("4 of 12 set aside");
    expect(U.resultLine("still", 12, 1)).toBe("12 re-affirmed, 1 refused");
    expect(U.resultLine("repoint", 1, 0)).toBe("1 re-affirmed");
    expect(U.resultLine("keep", 1, 0)).toBe("1 re-affirmed");
    expect(U.resultLine("remove", 2, 0)).toBe("2 removed");
    expect(U.resultLine("aside", 3, 0)).toBe("3 set aside");
    expect(U.resultLine("aside", 1_200, 2)).toBe(`${(1_200).toLocaleString()} set aside, 2 refused`);
    expect(U.progressLine("restore", 1, 2)).toBe("1 of 2 restored");
    expect(U.progressLine("keepAside", 1, 2)).toBe("1 of 2 kept set aside");
    expect(U.resultLine("restore", 2, 1)).toBe("2 restored, 1 refused");
    expect(U.resultLine("keepAside", 1, 0)).toBe("1 kept set aside");
    expect(U.refusalLine(new ApiError({ status: 404 }), "assumption/pg")).toBe(U.GONE_LINK);
    expect(
      U.refusalLine(
        new ApiError({ status: 409, detail: { reason: "successor_changed", successors: [{ key: "assumption/pg3" }] } }),
        "assumption/pg",
      ),
    ).toBe("What replaced assumption/pg changed since this page loaded: now assumption/pg3.");
    expect(U.refusalLine(new ApiError({ status: 409, detail: { reason: "no_successor" } }), "assumption/pg")).toBe(
      "What replaced assumption/pg changed since this page loaded: nothing live replaces it now.",
    );
  });

  it("says where a re-point left the edge, and a server a release behind", () => {
    const linked: LinkResult = { linked: true, from_key: "d", to_key: "u", relation: "depends_on" };
    expect(U.repointLine({ ...linked, repointed_to: "u2" }, "u")).toBe("Now rests on u2.");
    expect(
      U.repointLine(
        { ...linked, repointed_to: "u2", kept_old_edge: { reason: "live_rows_remain", other_successors: [] } },
        "u",
      ),
    ).toBe("Now rests on u2, and still on u, where another writer's copy is live.");
    expect(
      U.repointLine(
        { ...linked, repointed_to: "u2", kept_old_edge: { reason: "other_successors", other_successors: ["u3"] } },
        "u",
      ),
    ).toBe("Now rests on u2. u was also replaced by u3.");
    expect(U.behindLine({ ...linked, ignored_args: ["reaffirm"] }, "u")).toBe(
      "Settled by a server a release behind: this link's explanation and evidence were not kept, and it still rests on u.",
    );
    expect(U.behindLine(linked, "u")).toBeNull();
  });

  it("words the drawer's whole-row settles and the impact counts", () => {
    expect(U.stillTrueLine(3)).toBe(
      "This signs the text as verified by you and settles the notes from all 3 changed upstreams.",
    );
    expect(U.stillTrueDone(3)).toBe("Marked still true; the notes from 3 changed upstreams are settled.");
    expect(U.stillTrueDone(1, { moved: ["u2"] })).toBe(
      "Now rests on u2; marked still true; the note from its changed upstream is settled.",
    );
    expect(U.editLine([change()])).toBe(
      "This memory rests on assumption/pg (revised 12 Dec). Saving a change settles that note too.",
    );
    // Opened from the tab's group for one upstream, it names the others.
    const other = change({ key: "assumption/cache", changed_at: "2026-12-03 10:00:00" });
    expect(U.editLine([change(), other], "assumption/pg")).toBe(
      "This memory also rests on assumption/cache (revised 3 Dec). Saving a change settles that too.",
    );
    expect(U.editLine([change()], "assumption/pg")).toBe(U.editLine([change()]));
    // One clause per upstream key, its newest change: two changed rows at a key, or one key
    // reached by two relations, name it once.
    const older = change({ memory_id: "u-3", change: "superseded", changed_at: "2026-12-10 10:00:00" });
    const derived = change({ relation: "derived_from" });
    expect(U.editLine([change(), older, derived, other])).toBe(
      "This memory rests on assumption/pg (revised 12 Dec) and assumption/cache (revised 3 Dec). Saving a change settles those notes too.",
    );
    // One upstream per edge: two changed rows at one key count once, the unserved ones too.
    expect(U.changedUpstreams([change(), change({ memory_id: "u-3" }), other], 5)).toBe(7);
    expect(U.refusedAfter(["u2"], U.GONE_LINK)).toBe(`Now rests on u2; ${U.GONE_LINK}`);
    expect(U.refusedAfter([], U.GONE_LINK)).toBe(U.GONE_LINK);
    expect(U.repointBox("u2", "u", 2)).toBe(
      "Rest on u2 instead of u (also settles 2 rows of other writers at this key)",
    );
    expect(U.restOnThis(12)).toBe("12 memories rest on this");
    expect(U.restOnThis(1)).toBe("1 memory rests on this");
    expect(U.editAlert(3)).toBe("3 memories rest on this; saving new wording flags them.");
    expect(U.mergeAdds(20, true)).toBe("At least 20 memories rest on the memories this deletes.");
  });
});

describe("the settle memory", () => {
  afterEach(() => vi.useRealTimers());

  it("drops a settled note for 20 s, unless its change is newer", () => {
    const c = change();
    const where = { namespace: "ns", fromKey: "decisions/db" };
    U.rememberSettled(
      [
        {
          upstream_key: c.key,
          relation: c.relation,
          change: c.change,
          changed_at: c.changed_at,
          rows: [{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" }],
        },
      ],
      where,
      1_000,
    );
    expect(U.settledHere("r-1", c, 2_000)).toBe(true);
    // The other relation's note on the same upstream is not this one.
    expect(U.settledHere("r-1", { ...c, relation: "derived_from" }, 2_000)).toBe(false);
    // A newer change on the edge shows.
    expect(U.settledHere("r-1", { ...c, changed_at: "2026-12-13 08:00:00" }, 2_000)).toBe(false);
    // The badge, which carries no memory id, is dropped by the row's key and writer.
    const row = { namespace: "ns", key: "decisions/db", agent: "a", user_id: "-", session_id: "-" };
    expect(U.settledHit(row, { key: c.key, changed_at: c.changed_at }, 2_000)).toBe(true);
    // After 20 s every replica holds the settle.
    expect(U.settledHere("r-1", c, 22_000)).toBe(false);
  });

  it("drops a row's notes from before a whole-row settle, by the server's time", () => {
    const row = { namespace: "ns", key: "decisions/x", agent: "a", user_id: "-", session_id: "-" };
    U.rememberRow("r-2", row, Date.parse("2026-12-13T10:00:00Z"), 1_000);
    expect(U.settledHere("r-2", change({ since: "2026-12-03 09:00:00" }), 2_000)).toBe(true);
    // A note whose reference time is after the settle came from a later change.
    expect(U.settledHere("r-2", change({ since: "2026-12-13 10:00:05" }), 2_000)).toBe(false);
    expect(U.settledHit(row, { key: "anything", changed_at: "2026-12-14 00:00:00" }, 2_000)).toBe(true);
  });
});

describe("the bulk runner", () => {
  it("sends one call per distinct edge, at most 4 at a time, and remembers what each settled", async () => {
    let inFlight = 0;
    let most = 0;
    const sent: unknown[] = [];
    const send = async (call: unknown) => {
      sent.push(call);
      inFlight += 1;
      most = Math.max(most, inFlight);
      await new Promise((r) => setTimeout(r, 5));
      inFlight -= 1;
      return { linked: true, from_key: "", to_key: "", relation: "depends_on", notes_settled: [] } as LinkResult;
    };
    // Each row's change carries the call for its own edge; two copies of one dependent key
    // share one edge, so they share one call.
    const of = (from: string) =>
      change({ keep_call: { op: "memory.link", arguments: { ...change().keep_call!.arguments, from_key: from } } });
    const calls = [
      ...Array.from({ length: 9 }, (_, i) => U.callFor("still", of(`decisions/${i}`), `decisions/${i}`, "ns")),
      U.callFor("still", of("decisions/0"), "decisions/0", "ns"),
    ];
    const seen: unknown[] = [];
    const out = await U.runSettles(calls, send, (o) => seen.push(o));
    expect(sent).toHaveLength(9);
    expect(out).toHaveLength(9);
    expect(seen).toHaveLength(9);
    expect(most).toBeLessThanOrEqual(4);
  });

  it("sets a row aside for the upstream it rests on, one call per key and user", async () => {
    const row = (key: string, user_id = "-") => ({
      key,
      memory_id: `m-${key}-${user_id}`,
      agent: "a",
      user_id,
      session_id: "-",
    });
    expect(U.asideCall(change(), row("decisions/db"), "ns")).toEqual({
      namespace: "ns",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      row: row("decisions/db"),
      restore: false,
    });
    expect(U.asideCall(change(), row("decisions/db"), "ns", true)).toMatchObject({ restore: true });
    // Two agents' team rows at one key share a call; a user's own row needs its own.
    const users: string[] = [];
    const calls = [
      U.asideCall(change(), row("decisions/db"), "ns"),
      U.asideCall(change(), { ...row("decisions/db"), agent: "b" }, "ns"),
      U.asideCall(change(), row("decisions/db", "bob"), "ns"),
    ];
    await U.runSettles(
      calls,
      async (call) => {
        users.push(call.row.user_id);
        return { notes_settled: [] };
      },
      () => {},
    );
    expect(users).toEqual(["-", "bob"]);
  });

  it("re-affirms with the change's own call, re-points to the successor and removes by tombstone", () => {
    expect(U.callFor("still", change(), "decisions/db", "ns")).toEqual({
      namespace: "ns",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      relation: "depends_on",
      reaffirm: true,
    });
    // Keep set aside re-affirms the edge as Still holds does.
    expect(U.callFor("keepAside", change({ change: "reinstated" }), "decisions/db", "ns")).toEqual(
      U.callFor("still", change(), "decisions/db", "ns"),
    );
    const replaced = change({ change: "superseded", successor });
    expect(U.callFor("repoint", replaced, "decisions/db", "ns")).toMatchObject({ successor_key: "assumption/pg2" });
    expect(U.callFor("keep", replaced, "decisions/db", "ns")).not.toHaveProperty("successor_key");
    expect(U.callFor("remove", change({ change: "retired" }), "decisions/db", "ns")).toEqual({
      namespace: "ns",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      relation: "depends_on",
      tombstone: true,
    });
  });

  it("groups entries by upstream with the newest change as the head, and its version steps", () => {
    const groups = U.groupEntries([
      entry("m1"),
      entry("m2", { changed_at: "2026-12-13 08:00:00", version_then: "150" }),
      entry("m3", { key: "assumption/cache" }),
    ]);
    expect(groups.map((g) => g.key)).toEqual(["assumption/pg", "assumption/cache"]);
    expect(groups[0].head.ref).toBe("m2");
    expect(groups[0].steps.map((s) => s.versionThen)).toEqual(["100", "150"]);
  });

  it("counts each row a settle reaches once, the other writers' rows the list carries included", () => {
    // My row A and another writer's row B at one key, both listed: 2 rows, 1 by others.
    const mine = entry("m1", { also_settles_other_writers: 1 }, "decisions/db");
    const theirs = entry("m2", { also_settles_other_writers: 0 }, "decisions/db");
    expect(U.reachOf([mine, theirs])).toEqual({ rows: 2, others: 1 });
    // Only my row listed: the other writer's row is counted from it.
    expect(U.reachOf([mine])).toEqual({ rows: 2, others: 1 });
    // A row listed twice (by two relations) is one row; another key adds its own.
    const again = entry("m1", { relation: "derived_from", also_settles_other_writers: 1 }, "decisions/db");
    const cache = entry("m3", { also_settles_other_writers: 2 }, "decisions/cache");
    expect(U.reachOf([mine, again, cache])).toEqual({ rows: 5, others: 3 });
  });

  it("rests on another row that replaced the upstream with the same re-point, to that row", () => {
    const replaced = change({ change: "superseded", successor });
    expect(U.alsoRestOnCall(replaced, "assumption/pg3", "decisions/db", "ns")).toEqual({
      namespace: "ns",
      from_key: "decisions/db",
      to_key: "assumption/pg",
      relation: "depends_on",
      reaffirm: true,
      successor_key: "assumption/pg3",
    });
  });
});

describe("counting what rests on a memory", () => {
  beforeEach(() => {
    countDependents.mockReset();
    knownUpstreamEdges.mockReset();
  });

  it("makes no call where the namespace holds no watched edge", async () => {
    knownUpstreamEdges.mockReturnValue(false);
    expect(await U.countRestingOn({ org: "o", namespace: "none" }, ["a", "b"])).toBeNull();
    expect(countDependents).not.toHaveBeenCalled();
  });

  it("reads the first 20 distinct keys, says at least beyond them and prints nothing for 0", async () => {
    knownUpstreamEdges.mockReturnValue(true);
    countDependents.mockResolvedValue(2);
    const keys = Array.from({ length: 25 }, (_, i) => `k${i}`);
    expect(await U.countRestingOn({ org: "o", namespace: "many" }, [...keys, "k0"])).toEqual({ n: 40, atLeast: true });
    expect(countDependents).toHaveBeenCalledTimes(20);
    // What was answered is said at once, with no read.
    expect(U.restingNow({ org: "o", namespace: "many" }, ["k1", "k2"])).toEqual({ n: 4, atLeast: false });
    countDependents.mockResolvedValue(0);
    expect(await U.countRestingOn({ org: "o", namespace: "zero" }, ["z"])).toBeNull();
  });

  it("keeps at most 4 counts out across every caller of the page", async () => {
    knownUpstreamEdges.mockReturnValue(true);
    let inFlight = 0;
    let most = 0;
    countDependents.mockImplementation(async () => {
      inFlight += 1;
      most = Math.max(most, inFlight);
      await new Promise((r) => setTimeout(r, 1));
      inFlight -= 1;
      return 1;
    });
    // A Conflicts page: each side counts its one key on its own.
    const sides = Array.from({ length: 100 }, (_, i) => U.countRestingOn({ org: "o", namespace: "sides" }, [`s${i}`]));
    expect(await Promise.all(sides)).toEqual(Array.from({ length: 100 }, () => ({ n: 1, atLeast: false })));
    expect(countDependents).toHaveBeenCalledTimes(100);
    expect(most).toBe(4);
  });

  it("counts what it could read when a read fails, as at least", async () => {
    knownUpstreamEdges.mockReturnValue(undefined);
    countDependents.mockImplementation(async (_s: unknown, key: string) => {
      if (key === "bad") throw new Error("down");
      return 3;
    });
    expect(await U.countRestingOn({ org: "o", namespace: "part" }, ["good", "bad"])).toEqual({ n: 3, atLeast: true });
  });
});
