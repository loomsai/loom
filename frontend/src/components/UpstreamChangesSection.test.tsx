// The memory drawer's Upstream changes section: its lines, the per-edge settles and what a
// read that could not check shows.
import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { linkEdge, type UpstreamChange } from "../api/upstream";
import { ApiError } from "../lib/errors";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";
import * as U from "../lib/upstream";
import { axeViolations } from "../test/axe";
import { UpstreamChangesSection } from "./UpstreamChangesSection";

vi.mock("../api/upstream", () => ({ linkEdge: vi.fn(), countDependents: vi.fn() }));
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

beforeEach(() => {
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

  it("says it could not check, and offers no settle", () => {
    section({ unknown: true, changes: [] });
    expect(screen.getByText(U.UNKNOWN)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
