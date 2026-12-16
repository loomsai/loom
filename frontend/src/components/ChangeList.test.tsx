import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, MemoryChange, MemoryChangesResponse } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ChangeList } from "./ChangeList";
import { dayAt, dayBound } from "./DateRange";

// The change list: the counts of the whole window, one row a key with no text, the
// coverage sentence, a later page read with the first page's bounds, and the two filters
// that end the period on a day and keep the list to one agent.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  // The real wrappers would call `fetch`.
  return { ...actual, memoryChanges: vi.fn(), listMemoryAgents: vi.fn(async () => []) };
});
import { listMemoryAgents, memoryChanges } from "../api";

const COVERAGE: Coverage = {
  clock: "record",
  known_as_of: "2030-01-01T09:00:00Z",
  namespace: "team",
  complete: true,
  gaps: [],
  summary: "Record time 2030-01-01T09:00:00Z in team: complete.",
};
const CUT: Coverage = {
  ...COVERAGE,
  complete: false,
  gaps: [{ kind: "memory", reason: "cut", count: 1 }],
  summary: "Record time 2030-01-01T09:00:00Z in team: incomplete.",
};

const change = (key: string, more: Partial<MemoryChange> = {}): MemoryChange => ({
  memory_key: key,
  agent: "bot",
  user_id: "-",
  session_id: "-",
  kind: "revised",
  version_before_text: "1893400000000000000",
  version_after_text: "1893488400000000000",
  changed_at: "2029-12-30T10:00:00Z",
  actor: "human:ana",
  source_class: "asserted",
  text_changed: true,
  versions_in_window: 1,
  ...more,
});

const page = (changes: MemoryChange[], more: Partial<MemoryChangesResponse> = {}): MemoryChangesResponse => ({
  since: "2029-12-01T00:00:00Z",
  until: "2030-01-01T09:00:00Z",
  changes,
  counts: { added: 1, revised: 1, retired: 0, deleted: 0, restored: 0 },
  truncated: false,
  next_cursor: null,
  coverage: COVERAGE,
  ...more,
});

const identity = { org: "acme", namespace: "team", agent: "dash", user_id: "*", session_id: "*" };
const SINCE = "2029-12-01T00:00:00Z";
// The clock of the cases that choose a day, and a day that ended before it.
const NOW = Date.parse("2030-01-10T12:00:00Z");
const ENDED = "2029-12-20";
const NONE = { added: 0, revised: 0, retired: 0, deleted: 0, restored: 0 };

/** The options of the read at `index`, without the signal of a first page. */
const sent = (index: number) => {
  const { signal: _, ...options } = vi.mocked(memoryChanges).mock.calls.at(index)?.[2] ?? {};
  return options;
};
const until = () => screen.getByLabelText("Until");
const chooseDay = (day: string) => fireEvent.change(until(), { target: { value: day } });
const agentItem = (value: string) => document.querySelector<HTMLElement>(`[cui-select-item][data-value="${value}"]`);
/** The values the open Agent select offers, in order. */
const agentItems = () =>
  [...document.querySelectorAll<HTMLElement>("[cui-select-item]")].map((item) => item.dataset.value);
async function openAgents() {
  await userEvent.click(screen.getByLabelText("Agent"));
  await waitFor(() => expect(agentItem("*")).not.toBeNull());
}
async function chooseAgent(value: string) {
  await openAgents();
  await userEvent.click(agentItem(value) as HTMLElement);
}

describe("ChangeList", () => {
  beforeEach(() => {
    vi.mocked(memoryChanges).mockReset();
    vi.mocked(listMemoryAgents).mockReset();
    vi.mocked(listMemoryAgents).mockResolvedValue([]);
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("shows the counts of the whole window, each key's kind and the coverage sentence", async () => {
    vi.mocked(memoryChanges).mockResolvedValueOnce(
      page([change("deploy/freeze", { kind: "added", version_before_text: null }), change("deploy/window")]),
    );
    render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    const list = await screen.findByTestId("change-list");
    expect(vi.mocked(memoryChanges).mock.calls[0]?.[1]).toBe("2029-12-01T00:00:00Z");
    for (const text of ["added 1", "revised 1", "retired 0", "deleted 0", "restored 0", "complete"]) {
      expect(list.textContent).toContain(text);
    }
    expect(screen.getByRole("button", { name: "deploy/freeze" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "deploy/window" })).toBeTruthy();
    expect(screen.getByTestId("change-list-coverage").textContent).toContain(COVERAGE.summary);
    expect(list.textContent).toContain("2029-12-30T10:00:00Z · human:ana");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("reads the next page with the cursor and the bounds as first sent, and keeps the first counts", async () => {
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("a")], { truncated: true, next_cursor: "c-2", coverage: CUT }))
      .mockResolvedValueOnce(
        page([change("b")], { counts: { added: 9, revised: 9, retired: 9, deleted: 9, restored: 9 } }),
      );
    render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    await screen.findByRole("button", { name: "a" });
    expect(screen.getByTestId("change-list-coverage").textContent).toContain("incomplete");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "b" });
    expect(vi.mocked(memoryChanges).mock.calls[1]?.[2]).toEqual({ cursor: "c-2" });
    expect(screen.getByRole("button", { name: "a" })).toBeTruthy();
    const list = screen.getByTestId("change-list");
    expect(list.textContent).toContain("added 1");
    expect(list.textContent).not.toContain("added 9");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Load more" })).toBeNull());
    expect(screen.getByTestId("change-list-coverage").textContent).toContain(COVERAGE.summary);
  });

  it("drops a later page that answers after the window changed", async () => {
    let answer: (page: MemoryChangesResponse) => void = () => {};
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("old")], { truncated: true, next_cursor: "c-2", coverage: CUT }))
      .mockImplementationOnce(() => new Promise<MemoryChangesResponse>((resolve) => (answer = resolve)))
      .mockResolvedValueOnce(page([change("new")]));
    const view = render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    await screen.findByRole("button", { name: "old" });
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    view.rerender(<ChangeList identity={identity} since="2029-12-15T00:00:00Z" />);
    await screen.findByRole("button", { name: "new" });
    answer(page([change("late")]));
    // The late answer is handled on a later turn: wait one before looking.
    await new Promise((turn) => setTimeout(turn, 0));
    expect(screen.queryByRole("button", { name: "late" })).toBeNull();
    expect(screen.queryByRole("button", { name: "old" })).toBeNull();
    expect(screen.getByRole("button", { name: "new" })).toBeTruthy();
  });

  it("says so when the read fails, and when no key changed", async () => {
    vi.mocked(memoryChanges).mockRejectedValueOnce(new Error("boom"));
    const first = render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    expect((await screen.findByRole("alert")).textContent).toBeTruthy();
    first.unmount();
    vi.mocked(memoryChanges).mockResolvedValueOnce(
      page([], { counts: { added: 0, revised: 0, retired: 0, deleted: 0, restored: 0 } }),
    );
    render(<ChangeList identity={identity} since="2029-12-02T00:00:00Z" />);
    expect((await screen.findByTestId("change-list")).textContent).toContain("No key changed");
  });

  it("keeps the rows to the kinds whose chips are pressed, and the counts to the whole window", async () => {
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("kept"), change("gone", { kind: "deleted" })], { next_cursor: "c-all" }))
      .mockResolvedValueOnce(
        page([change("gone", { kind: "deleted" })], { truncated: true, next_cursor: "c-deleted", coverage: CUT }),
      )
      .mockResolvedValueOnce(page([change("gone-too", { kind: "deleted" })]))
      .mockResolvedValueOnce(page([change("kept"), change("gone", { kind: "deleted" })]));
    render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    await screen.findByRole("button", { name: "kept" });
    const chip = () => screen.getByRole("button", { name: "deleted 0" });
    expect(chip().getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(chip());
    await waitFor(() => expect(screen.queryByRole("button", { name: "kept" })).toBeNull());
    await screen.findByRole("button", { name: "gone" });
    expect(vi.mocked(memoryChanges).mock.calls[1]?.[2]).toMatchObject({ kinds: ["deleted"] });
    expect(vi.mocked(memoryChanges).mock.calls[1]?.[2]?.cursor).toBeUndefined();
    expect(chip().getAttribute("aria-pressed")).toBe("true");
    // The chips hold the counts of the window, not of the kinds shown.
    expect(screen.getByRole("button", { name: "added 1" })).toBeTruthy();
    // A later page reads under the kinds its cursor was issued for.
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "gone-too" });
    expect(vi.mocked(memoryChanges).mock.calls[2]?.[2]).toEqual({ kinds: ["deleted"], cursor: "c-deleted" });
    // Pressed again, the chip lets every kind back in.
    fireEvent.click(chip());
    await screen.findByRole("button", { name: "kept" });
    expect(vi.mocked(memoryChanges).mock.calls[3]?.[2]?.kinds).toBeUndefined();
  });

  it("shows an error, and no row, for an answer that carries no coverage", async () => {
    const bare = { ...page([change("unsaid")]), coverage: undefined } as unknown as MemoryChangesResponse;
    vi.mocked(memoryChanges).mockResolvedValueOnce(bare);
    render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    expect((await screen.findByRole("alert")).textContent).toContain("no coverage");
    expect(screen.queryByRole("button", { name: "unsaid" })).toBeNull();
    expect(screen.queryByTestId("change-list")).toBeNull();
  });

  it("opens a changed key with its two versions ticked, and an added key with none", async () => {
    vi.mocked(memoryChanges).mockResolvedValueOnce(
      page([change("deploy/freeze", { kind: "added", version_before_text: null }), change("deploy/window")]),
    );
    const inspect = vi.fn();
    useStore.setState({ inspect });
    render(<ChangeList identity={identity} since="2029-12-01T00:00:00Z" />);
    fireEvent.click(await screen.findByRole("button", { name: "deploy/window" }));
    expect(inspect).toHaveBeenLastCalledWith("deploy/window", {
      agent: "bot",
      userId: "-",
      sessionId: "-",
      namespace: "team",
      exact: true,
      versions: ["1893400000000000000", "1893488400000000000"],
    });
    fireEvent.click(screen.getByRole("button", { name: "deploy/freeze" }));
    expect(inspect.mock.calls.at(-1)?.[1]).not.toHaveProperty("versions");
  });

  // Fails if the day is sent as its first instant (the day's changes are then left out),
  // or if a day that has not ended is sent: the server refuses a bound in the future.
  it("sends the end of the chosen day as until, and none for a day that has not ended", async () => {
    vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
    vi.mocked(memoryChanges).mockResolvedValue(page([change("a")]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    expect(sent(0)).toEqual({});
    chooseDay(ENDED);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(2));
    expect(sent(1)).toEqual({ until: dayBound(ENDED, true) });
    // The reader's own day, which ends after the clock's instant in any zone.
    const today = dayAt(new Date(NOW).toISOString());
    chooseDay(today);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(3));
    expect(sent(2)).toEqual({});
    expect(until()).toHaveValue(today);
    // Cleared, the field bounds nothing.
    chooseDay(ENDED);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(4));
    chooseDay("");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(5));
    expect(sent(4)).toEqual({});
  });

  it("sends the chosen agent, and none for Every agent", async () => {
    vi.mocked(listMemoryAgents).mockResolvedValue(["support-bot"]);
    vi.mocked(memoryChanges).mockResolvedValue(page([change("a")]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    expect(vi.mocked(listMemoryAgents).mock.calls[0]?.[0]).toEqual({ org: "acme", namespace: "team" });
    expect(screen.getByLabelText("Agent")).toHaveTextContent("Every agent");
    await chooseAgent("support-bot");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(2));
    expect(sent(1)).toEqual({ agent: "support-bot" });
    expect(screen.getByLabelText("Agent")).toHaveTextContent("support-bot");
    await chooseAgent("*");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(3));
    expect(sent(2)).toEqual({});
    // One read of the namespace's agents, whatever is chosen.
    expect(listMemoryAgents).toHaveBeenCalledTimes(1);
  });

  // Fails if a later page computes its options again: the server binds the cursor to the
  // options as sent, and a day that had not ended at the first page may have ended since.
  it("the next page sends until, agent and kinds as the first page sent them, with the cursor", async () => {
    vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
    vi.mocked(listMemoryAgents).mockResolvedValue(["support-bot"]);
    const cut = (cursor: string) => page([change(`row-${cursor}`)], { next_cursor: cursor, coverage: CUT });
    vi.mocked(memoryChanges).mockResolvedValue(cut("c-1"));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "row-c-1" });
    chooseDay(ENDED);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(2));
    await chooseAgent("support-bot");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(3));
    vi.mocked(memoryChanges).mockResolvedValueOnce(cut("c-2"));
    fireEvent.click(await screen.findByRole("button", { name: "deleted 0" }));
    await screen.findByRole("button", { name: "row-c-2" });
    const first = { until: dayBound(ENDED, true), agent: "support-bot", kinds: ["deleted"] };
    expect(sent(3)).toEqual(first);
    vi.mocked(memoryChanges).mockResolvedValueOnce(page([change("later")]));
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "later" });
    expect(sent(4)).toEqual({ ...first, cursor: "c-2" });

    // A day that has not ended sends no bound, and its later page sends none either,
    // though the day has ended by then.
    const today = dayAt(new Date(NOW).toISOString());
    vi.mocked(memoryChanges).mockResolvedValueOnce(cut("c-3"));
    chooseDay(today);
    await screen.findByRole("button", { name: "row-c-3" });
    expect(sent(5)).toEqual({ agent: "support-bot", kinds: ["deleted"] });
    vi.setSystemTime(NOW + 3 * 24 * 60 * 60 * 1000);
    vi.mocked(memoryChanges).mockResolvedValueOnce(page([change("last")]));
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "last" });
    expect(sent(6)).toEqual({ agent: "support-bot", kinds: ["deleted"], cursor: "c-3" });
  });

  // Fails if the select lists the page's agents alone (a page may hold one agent) or the
  // namespace's alone (they leave out an agent whose rows are all deleted).
  it("offers the agents of the namespace and of the rows listed", async () => {
    vi.mocked(listMemoryAgents).mockResolvedValue(["zeta-bot", "bot", "-"]);
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(
        page([change("a", { agent: "bot" }), change("b", { agent: "alpha" }), change("c", { agent: "-" })], {
          next_cursor: "c-2",
          coverage: CUT,
        }),
      )
      .mockResolvedValueOnce(page([change("d", { agent: "gone-bot", kind: "deleted" })]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    await openAgents();
    // Every agent first, then each agent once, sorted; the sentinel `-` is no writer.
    expect(agentItems()).toEqual(["*", "alpha", "bot", "zeta-bot"]);
    expect(agentItem("*")).toHaveTextContent("Every agent");
    await userEvent.keyboard("{Escape}");
    // A later page's agents join them.
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "d" });
    vi.mocked(memoryChanges).mockResolvedValue(page([change("d", { agent: "gone-bot", kind: "deleted" })]));
    await openAgents();
    expect(agentItems()).toEqual(["*", "alpha", "bot", "gone-bot", "zeta-bot"]);
    // The chosen agent's rows are the only ones listed then, and the others stay offered.
    await userEvent.click(agentItem("gone-bot") as HTMLElement);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(3));
    await screen.findByRole("button", { name: "d" });
    await openAgents();
    expect(agentItems()).toEqual(["*", "alpha", "bot", "gone-bot", "zeta-bot"]);
  });

  // Fails if the list of changes depends on the read of the namespace's agents.
  it("a failed agents read leaves Every agent and the rows' agents", async () => {
    vi.mocked(listMemoryAgents).mockRejectedValue(new Error("boom"));
    vi.mocked(memoryChanges).mockResolvedValue(page([change("a", { agent: "bot" })]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    expect(screen.queryByRole("alert")).toBeNull();
    await openAgents();
    expect(agentItems()).toEqual(["*", "bot"]);
  });

  // Fails if a cut list does not say how much of it is on screen, or says a total the
  // server did not count.
  it("says how many of the changed keys are shown beside Load more", async () => {
    const more = (count: number | null) => ({
      next_cursor: "c-next",
      coverage: { ...CUT, gaps: [{ kind: "memory", reason: "cut", count }] },
    });
    vi.mocked(memoryChanges)
      .mockResolvedValueOnce(page([change("a")], more(1)))
      .mockResolvedValueOnce(page([change("b")], more(3)))
      .mockResolvedValueOnce(page([change("c")], more(null)))
      .mockResolvedValueOnce(page([change("d")]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    const count = screen.getByRole("status");
    expect(count).toHaveTextContent(/^Showing 1 of 2$/);
    expect(count.parentElement).toContainElement(screen.getByRole("button", { name: "Load more" }));
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "b" });
    // The same element says the later page's count, so it is announced.
    expect(screen.getByRole("status")).toBe(count);
    expect(count).toHaveTextContent(/^Showing 2 of 5$/);
    // A cut the server did not count has no sentence.
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "c" });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    // With no cursor held nothing is left to reach.
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("button", { name: "d" });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("change-list")).not.toHaveTextContent("Showing");
  });

  // Fails if a failed read takes the filters away (the refusal of a day could then only
  // be answered by leaving the list), or remounts them and drops the focus.
  it("keeps the filters, and the focus on the date field, when a read is refused", async () => {
    vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
    vi.mocked(memoryChanges).mockResolvedValueOnce(page([change("a")]));
    render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    const field = until();
    field.focus();
    vi.mocked(memoryChanges).mockRejectedValueOnce(
      new ApiError({
        status: 422,
        code: "INVALID_INPUT",
        message: "until is at or before since; send a later until, or an earlier since",
      }),
    );
    chooseDay("2029-11-20");
    expect(await screen.findByRole("alert")).toHaveTextContent(/until is at or before since/);
    expect(screen.queryByTestId("change-list")).toBeNull();
    // The same field, with the day typed and the focus, and the select beside it.
    expect(until()).toBe(field);
    expect(field).toHaveValue("2029-11-20");
    expect(field).toHaveFocus();
    expect(screen.getByLabelText("Agent")).toBeInTheDocument();
    // Another day answers the refusal in place.
    vi.mocked(memoryChanges).mockResolvedValueOnce(page([change("b")]));
    chooseDay(ENDED);
    await screen.findByRole("button", { name: "b" });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(until()).toBe(field);
    expect(field).toHaveFocus();
  });

  it("the empty sentence names what narrowed the read", async () => {
    vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
    vi.mocked(listMemoryAgents).mockResolvedValue(["support-bot"]);
    vi.mocked(memoryChanges).mockResolvedValue(page([], { counts: NONE }));
    render(<ChangeList identity={identity} since={SINCE} />);
    const list = () => screen.getByTestId("change-list");
    await waitFor(() => expect(list()).toHaveTextContent("No key changed in this namespace after that time."));
    await chooseAgent("support-bot");
    await waitFor(() =>
      expect(list()).toHaveTextContent("No key of support-bot changed in this namespace after that time."),
    );
    await chooseAgent("*");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(3));
    chooseDay(ENDED);
    await waitFor(() => expect(list()).toHaveTextContent("No key changed in this namespace in that period."));
    await chooseAgent("support-bot");
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(5));
    fireEvent.click(await screen.findByRole("button", { name: "deleted 0" }));
    await waitFor(() =>
      expect(list()).toHaveTextContent(
        "No key of support-bot changed in one of the chosen ways in this namespace in that period.",
      ),
    );
  });

  it("is clean under axe with both filters", async () => {
    vi.mocked(listMemoryAgents).mockResolvedValue(["support-bot"]);
    vi.mocked(memoryChanges).mockResolvedValue(page([change("a")], { next_cursor: "c-2", coverage: CUT }));
    const { container } = render(<ChangeList identity={identity} since={SINCE} />);
    await screen.findByRole("button", { name: "a" });
    chooseDay(ENDED);
    await waitFor(() => expect(memoryChanges).toHaveBeenCalledTimes(2));
    await chooseAgent("support-bot");
    await screen.findByRole("button", { name: "a" });
    expect(screen.getByRole("status")).toHaveTextContent("Showing 1 of 2");
    expect(await axeViolations(container)).toEqual([]);
  });
});
