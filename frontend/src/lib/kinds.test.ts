import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, waitFor } from "../test/rtl";
import type { KindState, SetAside } from "../api/kinds";
import type { UpstreamChange } from "../api/upstream";
import {
  asideConfirm,
  isKind,
  kindLabel,
  noteLine,
  pursuit,
  restoreConfirm,
  setAsideWords,
  useExcerpts,
} from "./kinds";
import { invalidateShared } from "./sharedReads";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemoryById: vi.fn(),
}));
import { getMemoryById } from "../api";

// The cases of tests/unit/test_served_label.py: the dashboard prints the label the server's
// lines print for the same state.
const state = (kind: KindState["kind"], over: Partial<KindState> = {}): KindState => ({
  kind,
  status: "",
  status_by: "",
  status_on: "",
  ...over,
});
const aside = (reason: SetAside["reason"], note = "", on = "2026-12-15"): Pick<KindState, "set_aside"> => ({
  set_aside: { reason, note, on },
});
const refuted = { status: "refuted", status_by: "exp:latency-run", status_on: "2026-12-14" };

describe("kindLabel", () => {
  it("prints each label as the server does", () => {
    expect(kindLabel(state("hypothesis", refuted))).toBe("(refuted by exp:latency-run, 14 Dec)");
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "writer" }))).toBe("(refuted by its writer, 14 Dec)");
    expect(kindLabel(state("experiment", { status: "done", ...aside("priority", "", "2026-12-14") }))).toBe(
      "(set aside: priorities changed, 14 Dec)",
    );
    expect(kindLabel(state("decision", { status: "decided", ...aside("constraint", "infra budget cut") }))).toBe(
      '(set aside: a constraint, "infra budget cut", 15 Dec)',
    );
    expect(kindLabel(state("requirement", aside("premise", "hyp:x")))).toBe(
      '(set aside: a premise changed, "hyp:x", 15 Dec)',
    );
  });

  it("prints the note's first words for reason other", () => {
    const note = 'the vendor (acme) dropped "support" for this whole product line';
    expect(kindLabel(state("requirement", aside("other", note)))).toBe(
      '(set aside: "the vendor acme dropped support for this…", 15 Dec)',
    );
    expect(kindLabel(state("requirement", aside("other", "out of budget", "")))).toBe('(set aside: "out of budget")');
    expect(kindLabel(state("requirement", aside("other", "x".repeat(50), "")))).toBe(
      `(set aside: "${"x".repeat(40)}…")`,
    );
    expect(kindLabel(state("hypothesis", { status: "open", ...aside("priority", note, "") }))).toBe(
      '(set aside: priorities changed, "the vendor acme dropped support for this…")',
    );
  });

  it("cuts a long key with an ellipsis", () => {
    const key = `exp:${"k".repeat(80)}`;
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: key }))).toBe(
      `(refuted by ${key.slice(0, 60)}…, 14 Dec)`,
    );
    const whole = `exp:${"k".repeat(56)}`;
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: whole }))).toBe(`(refuted by ${whole}, 14 Dec)`);
  });

  it("folds the whitespace Python's str.split() folds", () => {
    // U+FEFF is no space to Python, so it is dropped as a format character; U+001F is one.
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "exp:a\ufeffb" }))).toBe(
      "(refuted by exp:ab, 14 Dec)",
    );
    expect(kindLabel(state("hypothesis", { ...refuted, status_by: "exp:a\u001fb" }))).toBe(
      "(refuted by exp:a b, 14 Dec)",
    );
    expect(kindLabel(state("requirement", aside("other", "infra\u001fbudget\ufeffcut")))).toBe(
      '(set aside: "infra budgetcut", 15 Dec)',
    );
  });

  it("prints nothing for a row that is pursued, or of no kind", () => {
    expect(kindLabel(state("hypothesis", { status: "supported", status_by: "exp:a", status_on: "2026-12-14" }))).toBe(
      "",
    );
    expect(kindLabel(state("experiment", { status: "planned" }))).toBe("");
    expect(kindLabel(undefined)).toBe("");
  });
});

describe("setAsideWords", () => {
  it("reads a refuted row's set-aside, which the refuted label hides", () => {
    const both = state("hypothesis", { ...refuted, ...aside("scope") });
    expect(kindLabel(both)).toBe("(refuted by exp:latency-run, 14 Dec)");
    expect(setAsideWords(both)).toBe("set aside: out of scope, 15 Dec");
    expect(setAsideWords(state("hypothesis", refuted))).toBe("");
    expect(setAsideWords(null)).toBe("");
  });
});

describe("pursuit", () => {
  it("follows record_kinds.pursuit: refuted wins over set aside", () => {
    expect(pursuit(state("hypothesis", refuted))).toBe("refuted");
    expect(pursuit(state("hypothesis", { ...refuted, ...aside("scope") }))).toBe("refuted");
    expect(pursuit(state("hypothesis", { status: "open", ...aside("scope") }))).toBe("set_aside");
    expect(pursuit(state("decision", { status: "decided", ...aside("premise", "hyp:x") }))).toBe("set_aside");
    // Only a hypothesis is refuted; an experiment's status is planned or done.
    expect(pursuit(state("experiment", { status: "refuted" }))).toBe("");
    expect(pursuit(state("hypothesis", { status: "supported" }))).toBe("");
    expect(pursuit(undefined)).toBe("");
  });
});

describe("isKind", () => {
  it("takes the four kinds and no other type", () => {
    for (const kind of ["requirement", "hypothesis", "experiment", "decision"]) expect(isKind(kind)).toBe(true);
    for (const other of ["semantic", "definition", "", null, undefined]) expect(isKind(other)).toBe(false);
  });
});

const upstream = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "hyp:ledger-latency",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "refuted",
  changed_at: "2026-12-14 10:00:00",
  changed_by: "human:alice",
  cause: { kind: "experiment", experiment_key: "exp:latency-run" },
  since: "2026-12-03 09:00:00",
  also_settles_other_writers: 0,
  ...over,
});
const asideBy = (reason: SetAside["reason"], note = "") =>
  upstream({ change: "set_aside", changed_at: "2026-12-15 10:00:00", cause: { kind: "set_aside", reason, note } });

describe("noteLine", () => {
  it("words a refuted upstream as the PRD's note, by its experiment or its writer", () => {
    expect(noteLine(upstream(), "Ledger p99 stays under 50 ms with FINAL")).toBe(
      'Rests on "Ledger p99 stays under 50 ms with FINAL", refuted by exp:latency-run on 14 Dec. Does this still hold?',
    );
    expect(noteLine(upstream({ cause: { kind: "writer" } }), "x")).toBe(
      'Rests on "x", refuted by its writer on 14 Dec. Does this still hold?',
    );
  });

  it("words a set-aside upstream with its reason, or the note's first words for other", () => {
    expect(noteLine(asideBy("premise", "hyp:x"), "Use the ledger cache")).toBe(
      'Rests on "Use the ledger cache", set aside on 15 Dec (a premise changed), though it may still be right. Is this still needed?',
    );
    expect(noteLine(asideBy("other", "the vendor (acme) dropped support for this whole product line"), "y")).toBe(
      'Rests on "y", set aside on 15 Dec (the vendor acme dropped support for this…), though it may still be right. Is this still needed?',
    );
  });

  // Fails if a row set aside for its premise is not told that the premise holds again.
  it("words a premise that holds again, naming who brought it back when the change says", () => {
    const back = upstream({ change: "reinstated", changed_at: "2026-12-16 10:00:00", cause: undefined });
    expect(noteLine(back, "Ledger p99 stays under 50 ms")).toBe(
      'Rested on "Ledger p99 stays under 50 ms", which holds again since 16 Dec (alice). Bring this back?',
    );
    expect(noteLine({ ...back, changed_by: null }, null)).toBe(
      "Rested on hyp:ledger-latency, which holds again since 16 Dec. Bring this back?",
    );
  });

  it("names the upstream by its key when its text could not be read, and words no other change", () => {
    expect(noteLine(upstream(), null)).toBe(
      "Rests on hyp:ledger-latency, refuted by exp:latency-run on 14 Dec. Does this still hold?",
    );
    expect(noteLine(upstream({ change: "revised", cause: undefined }), "x")).toBeNull();
  });
});

describe("useExcerpts", () => {
  afterEach(() => {
    cleanup();
    invalidateShared("excerpt:");
    vi.mocked(getMemoryById).mockReset();
  });

  it("reads each refuted, set-aside or reinstated upstream once for every caller, cut at a space", async () => {
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "u-1",
      namespace: "team",
      memory_key: "hyp:ledger-latency",
      value: `Ledger p99 stays under 50 ms ${"with FINAL ".repeat(10)}`,
      version: 1,
      pinned: false,
      created_at: null,
    });
    const changes = [
      upstream(),
      upstream({ change: "revised", memory_id: "u-2" }),
      upstream({ change: "reinstated", memory_id: "u-3" }),
    ];
    const one = renderHook(() => useExcerpts("acme", changes));
    const two = renderHook(() => useExcerpts("acme", changes));
    // Still reading: absent.
    expect(one.result.current.has("u-1")).toBe(false);
    const cut = "Ledger p99 stays under 50 ms with FINAL with FINAL with FINAL with FINAL with…";
    await waitFor(() => expect(one.result.current.get("u-1")).toBe(cut));
    await waitFor(() => expect(two.result.current.get("u-1")).toBe(cut));
    expect(one.result.current.has("u-2")).toBe(false);
    await waitFor(() => expect(one.result.current.get("u-3")).toBe(cut));
    expect(getMemoryById).toHaveBeenCalledTimes(2);
    expect(getMemoryById).toHaveBeenCalledWith("acme", "u-1", { omit_high_value: true });
  });

  it("keeps four reads out at once over many upstreams", async () => {
    const gone = {
      found: false,
      memory_id: "",
      namespace: "team",
      memory_key: "",
      value: null,
      version: 0,
      pinned: false,
      created_at: null,
    };
    const waiting: (() => void)[] = [];
    vi.mocked(getMemoryById).mockImplementation(() => new Promise((answer) => waiting.push(() => answer(gone))));
    const changes = Array.from({ length: 6 }, (_, i) => upstream({ memory_id: `u-${i}` }));
    const { result } = renderHook(() => useExcerpts("acme", changes));
    await waitFor(() => expect(getMemoryById).toHaveBeenCalledTimes(4));
    for (const answer of waiting.splice(0)) answer();
    await waitFor(() => expect(getMemoryById).toHaveBeenCalledTimes(6));
    for (const answer of waiting.splice(0)) answer();
    await waitFor(() => expect(result.current.size).toBe(6));
  });

  it("answers null for a failed read and for a row served without its value", async () => {
    vi.mocked(getMemoryById).mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce({
      found: true,
      memory_id: "u-2",
      namespace: "team",
      memory_key: "secret",
      value: null,
      version: 1,
      pinned: false,
      created_at: null,
    });
    const { result } = renderHook(() => useExcerpts("acme", [upstream(), upstream({ memory_id: "u-2" })]));
    await waitFor(() =>
      expect([...result.current.entries()]).toEqual([
        ["u-1", null],
        ["u-2", null],
      ]),
    );
  });
});

describe("the set-aside confirms", () => {
  it("word one row and several", () => {
    expect(asideConfirm("dec:y", 1)).toEqual({
      title: "Set dec:y aside because a premise changed?",
      message: "It stays findable, labelled set aside, and the memories that rest on it get a note.",
      confirmLabel: "Set aside",
    });
    expect(asideConfirm("dec:y", 3)).toEqual({
      title: "Set these 3 aside because a premise changed?",
      message: "They stay findable, labelled set aside, and the memories that rest on them get a note.",
      confirmLabel: "Set aside",
    });
    expect(restoreConfirm("dec:y")).toEqual({
      title: "Bring dec:y back?",
      message:
        "It is no longer labelled set aside. The notes its set-aside raised clear, and the notes it settled show again.",
      confirmLabel: "Restore",
    });
    expect(restoreConfirm("dec:y", 3)).toEqual({
      title: "Bring these 3 back?",
      message:
        "They are no longer labelled set aside. The notes their set-aside raised clear, and the notes it settled show again.",
      confirmLabel: "Restore",
    });
  });
});
