// The memory drawer's Upstream changes section: its lines, the per-edge settles and what a
// read that could not check shows.
import { act, cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemoryById, type MemoryById } from "../api";
import { restoreRow, setAside, type KindState } from "../api/kinds";
import { linkEdge, type UpstreamChange } from "../api/upstream";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { asideConfirm, restoreConfirm } from "../lib/kinds";
import { invalidateShared } from "../lib/sharedReads";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";
import * as U from "../lib/upstream";
import { axeViolations } from "../test/axe";
import { UpstreamChangesSection } from "./UpstreamChangesSection";

vi.mock("../api/upstream", () => ({ linkEdge: vi.fn(), countDependents: vi.fn() }));
vi.mock("../api/kinds", () => ({ setAside: vi.fn(), restoreRow: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  getMemoryById: vi.fn(),
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
}));

const change = (over: Partial<UpstreamChange> = {}): UpstreamChange => ({
  key: "assumption/x",
  memory_id: "u-1",
  agent: "a",
  user_id: "-",
  session_id: "-",
  relation: "depends_on",
  change: "superseded",
  changed_at: "2026-12-12 14:05:00",
  changed_by: "human:bob",
  successor: { key: "assumption/x2", memory_id: "u-2", agent: "a", user_id: "-", session_id: "-" },
  since: "2026-12-03 09:00:00",
  also_settles_other_writers: 0,
  keep_call: {
    op: "memory.link",
    arguments: {
      namespace: "team",
      from_key: "decisions/db",
      to_key: "assumption/x",
      relation: "depends_on",
      reaffirm: true,
    },
  },
  ...over,
});

const onOpen = vi.fn();
const onSettled = vi.fn();
const section = (over: Partial<Parameters<typeof UpstreamChangesSection>[0]> = {}) =>
  render(
    <UpstreamChangesSection
      scope={{ org: "acme", namespace: "team" }}
      memoryKey="decisions/db"
      row={{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" }}
      changes={[change()]}
      unknown={false}
      linkReason={null}
      repointBoxes={null}
      stillTrue={null}
      readOnly={false}
      onOpen={onOpen}
      onSettled={onSettled}
      {...over}
    />,
  );

// A line under a refuted hypothesis, on a row of one of the four kinds.
const refuted = change({
  key: "hyp:x",
  memory_id: "u-h",
  change: "refuted",
  changed_at: "2026-12-14 10:00:00",
  successor: null,
  cause: { kind: "experiment", experiment_key: "exp:run" },
});
const decided: KindState = { kind: "decision", status: "decided", status_by: "", status_on: "" };
const hypothesisRow = (value: unknown): MemoryById => ({
  found: true,
  memory_id: "u-h",
  namespace: "team",
  memory_key: "hyp:x",
  value,
  version: 1,
  pinned: false,
  created_at: null,
});
const ASIDE = U.lineNames.setAsideToo("hyp:x");
const onStateChanged = vi.fn();

// A line on a decision set aside for its premise, hyp:x, which holds again.
const reinstated = change({
  key: "hyp:x",
  memory_id: "u-h",
  change: "reinstated",
  changed_at: "2026-12-16 10:00:00",
  changed_by: "human:alice",
  successor: null,
  keep_call: {
    op: "memory.link",
    arguments: { namespace: "team", from_key: "decisions/db", to_key: "hyp:x", relation: "depends_on", reaffirm: true },
  },
});
const asideForX: KindState = { ...decided, set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" } };
const KEEP = U.lineNames.keepSetAside("hyp:x");
const RESTORE = U.lineNames.restore("hyp:x");

beforeEach(() => {
  invalidateShared("excerpt:");
  vi.mocked(getMemoryById).mockReset().mockResolvedValue(hypothesisRow("Ledger p99 stays under 50 ms"));
  vi.mocked(setAside).mockReset();
  vi.mocked(restoreRow).mockReset();
  onStateChanged.mockClear();
  vi.mocked(linkEdge).mockReset();
  vi.mocked(confirmAction).mockClear();
  vi.mocked(toast).mockClear();
  onOpen.mockClear();
  onSettled.mockClear();
});
afterEach(cleanup);

describe("the drawer's Upstream changes section", () => {
  // Fails if a trunk's review is offered a link write, or loses the notice that a row this
  // one rests on changed.
  it("read only keeps the lines, Open upstream and Compare, and draws no settle", () => {
    section({
      readOnly: true,
      repointBoxes: <p>Re-point first</p>,
      stillTrue: (
        <button type="button" onClick={() => {}}>
          Still true
        </button>
      ),
    });
    expect(screen.getByText(/assumption\/x was superseded on 12 Dec by bob; replaced by/)).toBeInTheDocument();
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label") ?? b.textContent)).toEqual([
      "assumption/x2",
      U.lineNames.openUpstream("assumption/x"),
      U.lineNames.compare("assumption/x"),
    ]);
    expect(screen.queryByText("Re-point first")).toBeNull();
  });

  it("words each change as the tab's header, with the successor one click away", async () => {
    const { container } = section();
    expect(screen.getByText(/assumption\/x was superseded on 12 Dec by bob; replaced by/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "assumption/x2" }));
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ key: "assumption/x2", memory_id: "u-2" }));
    // The re-point comes first, each name carrying the upstream.
    const names = screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"));
    expect(names.indexOf("Rest on assumption/x2 instead of assumption/x")).toBeLessThan(
      names.indexOf("Still holds; keep resting on assumption/x"),
    );
    expect(await axeViolations(container)).toEqual([]);
  });

  it("re-points at once on a row with no other writers, and says where the edge rests", async () => {
    vi.mocked(linkEdge).mockResolvedValue({
      linked: true,
      from_key: "decisions/db",
      to_key: "assumption/x",
      relation: "depends_on",
      repointed_to: "assumption/x2",
      notes_settled: [],
    });
    section();
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x2 instead of assumption/x" }));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(linkEdge).toHaveBeenCalledWith("acme", expect.objectContaining({ successor_key: "assumption/x2" }));
    expect(toast).toHaveBeenCalledWith("Now rests on assumption/x2.", "ok");
    expect(onSettled).toHaveBeenCalled();
  });

  it("offers Rest on X too for each other row that replaced the upstream, after its line leaves", async () => {
    vi.mocked(linkEdge)
      .mockResolvedValueOnce({
        linked: true,
        from_key: "decisions/db",
        to_key: "assumption/x",
        relation: "depends_on",
        repointed_to: "assumption/x2",
        kept_old_edge: { reason: "other_successors", other_successors: ["assumption/x3", "assumption/x4"] },
        notes_settled: [],
      })
      .mockRejectedValueOnce(new ApiError({ status: 409, detail: { reason: "no_successor" } }))
      .mockResolvedValueOnce({
        linked: true,
        from_key: "decisions/db",
        to_key: "assumption/x",
        relation: "depends_on",
        repointed_to: "assumption/x4",
        notes_settled: [],
      });
    const { rerender } = section();
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x2 instead of assumption/x" }));
    // The drawer reads the row again, which no longer lists the settled change.
    rerender(
      <UpstreamChangesSection
        scope={{ org: "acme", namespace: "team" }}
        memoryKey="decisions/db"
        row={{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" }}
        changes={[]}
        unknown={false}
        linkReason={null}
        repointBoxes={null}
        stillTrue={null}
        readOnly={false}
        onOpen={onOpen}
        onSettled={onSettled}
      />,
    );
    expect(
      screen.getByText("Now rests on assumption/x2. assumption/x was also replaced by assumption/x3, assumption/x4."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x3 too" }));
    expect(vi.mocked(linkEdge).mock.calls[1]).toEqual([
      "acme",
      {
        namespace: "team",
        from_key: "decisions/db",
        to_key: "assumption/x",
        relation: "depends_on",
        reaffirm: true,
        successor_key: "assumption/x3",
      },
    ]);
    expect(toast).toHaveBeenLastCalledWith(
      "What replaced assumption/x changed since this page loaded: nothing live replaces it now.",
      "error",
    );
    // A refused one stays offered; one that answers leaves.
    expect(screen.getByRole("button", { name: "Rest on assumption/x3 too" })).toBeInTheDocument();
    onSettled.mockClear();
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x4 too" }));
    expect(vi.mocked(linkEdge).mock.calls[2][1]).toMatchObject({ successor_key: "assumption/x4" });
    expect(screen.queryByRole("button", { name: "Rest on assumption/x4 too" })).toBeNull();
    expect(toast).toHaveBeenLastCalledWith("Now rests on assumption/x4", "ok");
    // The drawer reads the row and its links again, and focus goes to the button left.
    expect(onSettled).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Rest on assumption/x3 too" })).toHaveFocus();
  });

  it("keeps Rest on X too offered when a server a release behind ran it as a plain link", async () => {
    vi.mocked(linkEdge)
      .mockResolvedValueOnce({
        linked: true,
        from_key: "decisions/db",
        to_key: "assumption/x",
        relation: "depends_on",
        repointed_to: "assumption/x2",
        kept_old_edge: { reason: "other_successors", other_successors: ["assumption/x3"] },
        notes_settled: [],
      })
      .mockResolvedValueOnce({
        linked: true,
        from_key: "decisions/db",
        to_key: "assumption/x",
        relation: "depends_on",
        ignored_args: ["reaffirm", "successor_key"],
      });
    section();
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x2 instead of assumption/x" }));
    await userEvent.click(screen.getByRole("button", { name: "Rest on assumption/x3 too" }));
    expect(toast).toHaveBeenLastCalledWith(
      "Settled by a server a release behind: this link's explanation and evidence were not kept, and it still rests on assumption/x.",
      "error",
    );
    expect(screen.getByRole("button", { name: "Rest on assumption/x3 too" })).toBeInTheDocument();
  });

  it("asks first when the settle also settles other writers' rows", async () => {
    vi.mocked(linkEdge).mockResolvedValue({ linked: true, from_key: "", to_key: "", relation: "depends_on" });
    const c = change({ change: "revised", successor: null, also_settles_other_writers: 2 });
    section({ changes: [c] });
    await userEvent.click(screen.getByRole("button", { name: "Still holds after this change, upstream assumption/x" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining(U.confirmOf("still", c, 1, U.rowReach(2))));
  });

  // Fails if a set-aside upstream, which a later server sends, reads as an identifier,
  // offers a Compare with no second text or loses its Still holds.
  it("words a set-aside upstream, offers Still holds, and no Compare", async () => {
    const { container } = section({
      changes: [change({ change: "set_aside", changed_at: "2026-12-15 10:00:00", successor: null })],
    });
    expect(screen.getByText(/assumption\/x was set aside on 15 Dec by bob/)).toBeInTheDocument();
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      U.lineNames.openUpstream("assumption/x"),
      U.lineNames.stillHolds("assumption/x"),
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("shows the settles of an edge once, under its newest change", () => {
    section({
      changes: [
        change({ change: "revised", successor: null }),
        change({ change: "revised", successor: null, changed_at: "2026-12-10 10:00:00", keep_call: null }),
      ],
    });
    expect(
      screen.getAllByRole("button", { name: "Still holds after this change, upstream assumption/x" }),
    ).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Open upstream assumption/x" })).toHaveLength(2);
  });

  it("keeps a viewer's settles unavailable and sends nothing", async () => {
    section({ linkReason: "Needs writer on team. An admin of it can grant that." });
    const keep = screen.getByRole("button", { name: "Still holds; keep resting on assumption/x" });
    expect(keep).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(keep);
    expect(linkEdge).not.toHaveBeenCalled();
  });

  it("offers Set this aside too after Still holds on a row of the four kinds that is pursued", async () => {
    const openHypothesis: KindState = { kind: "hypothesis", status: "open", status_by: "", status_on: "" };
    for (const kindState of [decided, openHypothesis]) {
      const { container, unmount } = section({
        changes: [refuted],
        memoryType: kindState.kind,
        kindState,
        onStateChanged,
      });
      const names = screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"));
      expect(names.slice(-2)).toEqual([U.lineNames.stillHolds("hyp:x"), ASIDE]);
      expect(await axeViolations(container)).toEqual([]);
      unmount();
    }
  });

  it("does not offer it on a plain fact, a set-aside or refuted row, or a trunk", () => {
    const aside: KindState = { ...decided, set_aside: { reason: "scope", note: "", on: "2026-12-15" } };
    const refutedRow: KindState = {
      kind: "hypothesis",
      status: "refuted",
      status_by: "exp:a",
      status_on: "2026-12-14",
    };
    for (const over of [
      { memoryType: "semantic" },
      { memoryType: "decision", kindState: aside },
      { memoryType: "hypothesis", kindState: refutedRow },
      { memoryType: "decision", kindState: decided, readOnly: true },
    ]) {
      const { unmount } = section({ changes: [refuted], ...over });
      expect(screen.queryByRole("button", { name: ASIDE })).toBeNull();
      unmount();
    }
  });

  it("asks first, sets the row aside for its premise and announces its new label", async () => {
    vi.mocked(setAside).mockResolvedValue({
      memory_key: "dec:y",
      rows: [{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-", changed: true }],
      kind_state: { ...decided, set_aside: { reason: "premise", note: "hyp:x", on: "2026-12-15" } },
      notes_settled: [],
    });
    section({ memoryKey: "dec:y", changes: [refuted], memoryType: "decision", kindState: decided, onStateChanged });
    await userEvent.click(screen.getByRole("button", { name: ASIDE }));
    expect(confirmAction).toHaveBeenCalledWith(asideConfirm("dec:y", 1));
    expect(setAside).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      { key: "dec:y", memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" },
      "premise",
      "hyp:x",
    );
    expect(toast).toHaveBeenCalledWith('dec:y (set aside: a premise changed, "hyp:x", 15 Dec)', "ok");
    expect(onStateChanged).toHaveBeenCalled();
    expect(linkEdge).not.toHaveBeenCalled();
  });

  it("writes nothing when the set-aside is cancelled, and words a refusal by errorLine", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    section({ changes: [refuted], memoryType: "decision", kindState: decided, onStateChanged });
    await userEvent.click(screen.getByRole("button", { name: ASIDE }));
    expect(setAside).not.toHaveBeenCalled();
    const refusal = new ApiError({ status: 404, code: "NOT_FOUND", message: "no live row under 'decisions/db'" });
    vi.mocked(setAside).mockRejectedValue(refusal);
    await userEvent.click(screen.getByRole("button", { name: ASIDE }));
    expect(toast).toHaveBeenCalledWith(errorLine(refusal), "error");
    expect(onStateChanged).not.toHaveBeenCalled();
  });

  it("prints the line's note once the upstream's text is read, busy until then", async () => {
    let answer: (r: MemoryById) => void = () => {};
    vi.mocked(getMemoryById).mockImplementationOnce(() => new Promise((r) => (answer = r)));
    section({ changes: [refuted] });
    const line = screen.getByText(/hyp:x was refuted on 14 Dec by bob/).closest("li");
    expect(line).toHaveAttribute("aria-busy", "true");
    await act(async () => answer(hypothesisRow("Ledger p99 stays under 50 ms")));
    expect(
      screen.getByText('Rests on "Ledger p99 stays under 50 ms", refuted by exp:run on 14 Dec. Does this still hold?'),
    ).toBeInTheDocument();
    expect(line).not.toHaveAttribute("aria-busy");
  });

  // Fails if a row whose premise holds again is offered Still holds or Set this aside too, or
  // no way back.
  it("words a premise that holds again and offers Keep set aside, then Restore, in place of the other settles", async () => {
    const { container } = section({
      changes: [reinstated],
      memoryType: "decision",
      kindState: asideForX,
      onStateChanged,
    });
    expect(screen.getByText(/hyp:x was reinstated on 16 Dec by alice/)).toBeInTheDocument();
    expect(
      await screen.findByText(
        'Rested on "Ledger p99 stays under 50 ms", which holds again since 16 Dec (alice). Bring this back?',
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
      U.lineNames.openUpstream("hyp:x"),
      KEEP,
      RESTORE,
    ]);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks before Restore, brings the row back, drops the note it ended and says so", async () => {
    vi.mocked(restoreRow).mockResolvedValue({
      memory_key: "decisions/db",
      rows: [{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-", changed: true }],
      kind_state: decided,
      notes_settled: [
        {
          upstream_key: "hyp:x",
          relation: "depends_on",
          change: "reinstated",
          changed_at: reinstated.changed_at,
          rows: [{ memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" }],
        },
      ],
    });
    section({ changes: [reinstated], memoryType: "decision", kindState: asideForX, onStateChanged });
    await userEvent.click(screen.getByRole("button", { name: RESTORE }));
    expect(confirmAction).toHaveBeenCalledWith(restoreConfirm("decisions/db"));
    expect(restoreRow).toHaveBeenCalledWith(
      { org: "acme", namespace: "team" },
      { key: "decisions/db", memory_id: "r-1", agent: "a", user_id: "-", session_id: "-" },
    );
    expect(toast).toHaveBeenCalledWith("Restored decisions/db", "ok");
    expect(onStateChanged).toHaveBeenCalled();
    expect(U.settledHere("r-1", reinstated)).toBe(true);
    expect(linkEdge).not.toHaveBeenCalled();
  });

  it("writes nothing when Restore is cancelled, and words a refusal by errorLine", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    section({ changes: [reinstated], memoryType: "decision", kindState: asideForX, onStateChanged });
    await userEvent.click(screen.getByRole("button", { name: RESTORE }));
    expect(restoreRow).not.toHaveBeenCalled();
    const refusal = new ApiError({ status: 404, code: "NOT_FOUND", message: "no live row under 'decisions/db'" });
    vi.mocked(restoreRow).mockRejectedValue(refusal);
    await userEvent.click(screen.getByRole("button", { name: RESTORE }));
    expect(toast).toHaveBeenCalledWith(errorLine(refusal), "error");
    expect(onStateChanged).not.toHaveBeenCalled();
  });

  it("keeps the row set aside by re-affirming the edge, and says what it did", async () => {
    vi.mocked(linkEdge).mockResolvedValue({
      linked: true,
      from_key: "decisions/db",
      to_key: "hyp:x",
      relation: "depends_on",
    });
    section({ changes: [reinstated], memoryType: "decision", kindState: asideForX, onStateChanged });
    await userEvent.click(screen.getByRole("button", { name: KEEP }));
    expect(confirmAction).not.toHaveBeenCalled();
    expect(linkEdge).toHaveBeenCalledWith("acme", {
      namespace: "team",
      from_key: "decisions/db",
      to_key: "hyp:x",
      relation: "depends_on",
      reaffirm: true,
    });
    expect(toast).toHaveBeenCalledWith("1 kept set aside", "ok");
    expect(onSettled).toHaveBeenCalled();
    expect(onStateChanged).not.toHaveBeenCalled();
    expect(restoreRow).not.toHaveBeenCalled();
  });

  it("says it could not check, and offers no settle", () => {
    section({ unknown: true, changes: [] });
    expect(screen.getByText(U.UNKNOWN)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
