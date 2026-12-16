import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary } from "../../api";
import { codeAgentSessions, codeSessionTimeline, type CodeSessionTimeline } from "../../api/agentUse";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { sessionRow, sessionsPage, timeline, timelineStep } from "../../test/agentUse";
import { codeRepoFixture } from "../../test/codeRepos";
import { must } from "../../test/must";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { SessionTimelinePage } from "./SessionTimeline";

// One session's code lookups in order: code calls and the local reads and searches its code
// hook checked, each row expanding in place; the calls that named no session in a lane of
// their own; and what only one of two compared sessions touched.

vi.mock("../../api/agentUse", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/agentUse")>()),
  codeSessionTimeline: vi.fn(),
  codeAgentSessions: vi.fn(),
}));

const SESSION = "sess-0001-aaaa-bbbb";
const MAIN: CodeRepoSummary = { ...codeRepoFixture, namespace: "code-app", repo: "acme/app", branch: "main" };
const DEV: CodeRepoSummary = { ...MAIN, namespace: "code-app-dev", branch: "dev" };
const START = "2026-12-10T10:00:00Z";
const at = (s: number) => new Date(Date.parse(START) + s * 1000).toISOString();

const search = timelineStep({
  kind: "code_call",
  ts: START,
  op: "code.search",
  query: "where is the cart total computed",
  route: "hybrid",
  returned_paths: ["src/cart.py", "src/total.py"],
  returned_ids: ["sym:cart.total"],
  result_count: 2,
  origin: "tool",
  trace_run_id: "trace-0001",
  tool: "",
  path: "",
  decision: "",
  reason: "",
  outcome: "followed",
});
const answer = timelineStep({
  ts: at(42),
  tool: "Read",
  path: "src/cart.py",
  start_line: 10,
  end_line: 40,
  decision: "answered",
  reason: "",
  event_id: "ev-answer",
  op: "code.read",
  outcome: "re_ran",
});
const rerun = timelineStep({
  ts: at(12 * 60 + 4),
  tool: "Bash:cat",
  path: "src/cart.py",
  decision: "ran_locally",
  reason: "repeat_allowed",
  follow: "re_ran",
  event_id: "ev-rerun",
  follows: "ev-answer",
});
const workaround = timelineStep({
  ts: at(13 * 60),
  tool: "Grep",
  path: "src/cart.py",
  decision: "ran_locally",
  reason: "single_file_grep",
  follow: "worked_around",
  event_id: "ev-around",
  follows: "ev-elsewhere",
});
const STEPS = [search, answer, rerun, workaround];
const lane = timelineStep({
  kind: "code_call",
  ts: at(300),
  op: "code.callers",
  query: "callers of total",
  result_count: 3,
  trace_run_id: "trace-lane",
  tool: "",
  path: "",
  decision: "",
  reason: "",
});

/** A read that lands when the test says. */
function pending<T>(): { promise: Promise<T>; land: (value: T) => Promise<void> } {
  let resolve: (value: T) => void = () => {};
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, land: (value) => act(async () => resolve(value)) };
}

const navigate = vi.fn();
const askedTimeline = () => vi.mocked(codeSessionTimeline).mock.calls.map(([q]) => q);
const askedSessions = () => vi.mocked(codeAgentSessions).mock.calls.map(([q]) => q);

function show(address = `/repositories?session=${SESSION}`, state: unknown = null) {
  window.history.replaceState(state, "", address);
  return render(<SessionTimelinePage org="dev" session={SESSION} repos={[MAIN, DEV]} />);
}

const steps = () => must(document.getElementById("session-steps"), "the steps");
const rows = (list: HTMLElement) => [...list.querySelectorAll<HTMLElement>(".list-row")];
const head = (row: HTMLElement) => must(row.querySelector<HTMLElement>("[data-row-open]"), "the row's head");

async function tipOf(el: HTMLElement): Promise<string> {
  act(() => el.focus());
  return (await screen.findByRole("tooltip")).textContent ?? "";
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-10T12:00:00Z") });
  navigate.mockReset();
  useStore.setState({ navigate });
  vi.mocked(codeSessionTimeline).mockReset().mockResolvedValue(timeline(STEPS));
  vi.mocked(codeAgentSessions).mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
});

describe("a session's timeline", () => {
  it("reads the session over the last 30 days and draws its steps in order, each after the start", async () => {
    const { container } = show();
    await screen.findByText("4 steps", { exact: false });
    expect(askedTimeline()).toEqual([{ org: "dev", session_id: SESSION, compare_with: "", since_hours: 720 }]);
    const [call, read, cat, grep] = rows(steps());
    expect([call, read, cat, grep].map((r) => head(r).querySelector("time [aria-hidden]")?.textContent)).toEqual([
      "+0:00",
      "+0:42",
      "+12:04",
      "+13:00",
    ]);
    expect(head(call)).toHaveTextContent("Code search");
    expect(head(call)).toHaveTextContent("where is the cart total computed");
    expect(call).toHaveTextContent("2 results");
    expect(head(read)).toHaveTextContent("Read");
    expect(head(read)).toHaveTextContent("src/cart.py:10-40");
    expect(read).toHaveTextContent("answered from the index");
    expect(head(cat)).toHaveTextContent("Shell read (cat)");
    expect(within(cat).getByText("ran locally: asked again after an answer")).toBeInTheDocument();
    // No op name outside a row's details.
    expect(steps()).not.toHaveTextContent("code.search");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("says each step's time after the start to a screen reader", async () => {
    show();
    await screen.findByText("4 steps", { exact: false });
    const cat = rows(steps())[2];
    expect(must(head(cat).querySelector("time .sr-only"), "time").textContent).toBe(
      "12 min 4 s after the session started",
    );
  });

  it("opens a row with Enter: the op in mono, what it returned once each and its trace id to copy", async () => {
    const user = userEvent.setup();
    // A call lists a file once per unit it returned from it.
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline([{ ...search, returned_paths: ["src/cart.py", "src/cart.py", "src/total.py"] }, ...STEPS.slice(1)]),
    );
    show();
    await screen.findByText("4 steps", { exact: false });
    const call = rows(steps())[0];
    act(() => head(call).focus());
    await user.keyboard("{Enter}");
    expect(head(call)).toHaveAttribute("aria-expanded", "true");
    const op = within(call).getByText("code.search");
    expect(op.closest("dd")).toHaveClass("font-mono");
    expect(within(call).getAllByText("src/cart.py")).toHaveLength(1);
    expect(within(call).getByText("src/total.py")).toBeInTheDocument();
    expect(within(call).getByText("sym:cart.total")).toBeInTheDocument();
    expect(within(call).getByText("trace-0001")).toBeInTheDocument();
    expect(within(call).getByRole("button", { name: "Copy trace id" })).toBeInTheDocument();
  });

  it("hides a query its reader may not read, and a restricted repository's path", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline([
        { ...search, query: "", query_hidden: true },
        { ...answer, path: "a3f9c2d1e0", redacted: true },
      ]),
    );
    show();
    expect(await screen.findByText("query hidden: visible to its author and maintainers")).toBeInTheDocument();
    expect(screen.getByText("path hidden: restricted repository")).toBeInTheDocument();
    expect(screen.queryByText(/a3f9c2d1e0/)).toBeNull();
  });

  it("shows no query of a restricted repository's code call, in the row or its details", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([{ ...search, query: "9f2c41ab", redacted: true }]));
    show();
    const call = must(
      (await screen.findByText("query hidden: restricted repository")).closest<HTMLElement>(".list-row"),
      "the row",
    );
    act(() => head(call).focus());
    await user.keyboard("{Enter}");
    expect(head(call)).toHaveAttribute("aria-expanded", "true");
    expect(within(call).getByText("code.search")).toBeInTheDocument();
    expect(call).not.toHaveTextContent("9f2c41ab");
  });

  it("draws re-ran and worked around as warnings, and an answer's outcome", async () => {
    show();
    await screen.findByText("4 steps", { exact: false });
    const [call, read, cat, grep] = rows(steps());
    expect(within(call).getByText("outcome: followed")).toBeInTheDocument();
    expect(within(read).getByText("outcome: re-ran")).toBeInTheDocument();
    const badge = (row: HTMLElement, text: string) =>
      must(within(row).getByText(text).closest<HTMLElement>("[role=note]"), text);
    expect(badge(cat, "re-ran").querySelector('[class*="state_warning"]')).not.toBeNull();
    expect(badge(grep, "worked around").querySelector('[class*="state_warning"]')).not.toBeNull();
    expect(badge(call, "outcome: followed").querySelector('[class*="state_success"]')).not.toBeNull();
    expect(await tipOf(badge(cat, "re-ran"))).toBe(
      "The agent repeated the refused call, and the hook let it run. Code: re_ran.",
    );
  });

  it("goes from a follow-up to its answer when it is loaded, and says so when it is not", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("4 steps", { exact: false });
    const [, read, cat, grep] = rows(steps());
    await user.click(head(grep));
    expect(within(grep).getByText("an answer not on this page")).toBeInTheDocument();
    await user.click(head(cat));
    await user.click(within(cat).getByRole("button", { name: "the answer at +0:42" }));
    expect(head(read)).toHaveAttribute("aria-expanded", "true");
    expect(head(read)).toHaveFocus();
  });

  it("keeps the calls that named no session in a lane of their own, folded, never counted", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { unattributed: [lane], own: true }));
    show();
    await screen.findByText("4 steps", { exact: false });
    expect(screen.getByText("4 steps", { exact: false })).not.toHaveTextContent("5");
    expect(rows(steps())).toHaveLength(4);
    expect(steps()).not.toHaveTextContent("callers of total");
    const fold = screen.getByRole("button", { name: "Session unknown" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(await tipOf(screen.getByRole("button", { name: "About Session unknown" }))).toMatch(
      /^Your account made these code tool calls in this session's time window;/,
    );
    await user.click(fold);
    const laneList = must(document.getElementById("session-unknown"), "the lane");
    expect(rows(laneList)).toHaveLength(1);
    expect(laneList).toHaveTextContent("callers of total");
  });

  it("names the person whose calls the lane holds when the session is someone else's", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline(STEPS, { unattributed: [lane] }));
    show();
    await screen.findByText("4 steps", { exact: false });
    expect(
      screen.getByText("You see this session as a maintainer of the repositories it touched."),
    ).toBeInTheDocument();
    expect(await tipOf(screen.getByRole("button", { name: "About Session unknown" }))).toMatch(
      /^dana@acme\.dev made these code tool calls/,
    );
  });

  it("names the repository on each row when a lane call is on another repository than the steps", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(STEPS, { unattributed: [{ ...lane, namespace: "code-app-dev" }], own: true }),
    );
    show();
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Session unknown" }));
    const laneList = must(document.getElementById("session-unknown"), "the lane");
    expect(within(rows(laneList)[0]).getByText("acme/app @ dev")).toBeInTheDocument();
    expect(within(rows(steps())[0]).getByText("acme/app @ main")).toBeInTheDocument();
  });

  it("marks what only this session touched, lists both sides, and drops the compare in place", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(
      timeline(
        STEPS.map((s, i) => ({ ...s, only_here: i === 0 })),
        {
          compare: {
            session_id: "sess-other-0002",
            only_here: { paths: ["src/total.py"], symbols: ["sym:cart.total"] },
            only_there: { paths: Array.from({ length: 12 }, (_, i) => `src/other${i}.py`), symbols: [] },
          },
        },
      ),
    );
    show(`/repositories?session=${SESSION}&compare=sess-other-0002&hours=48`);
    await screen.findByText("4 steps", { exact: false });
    expect(askedTimeline()[0]).toMatchObject({ compare_with: "sess-other-0002", since_hours: 48 });
    const [call, read] = rows(steps());
    expect(within(call).getByText("only in this session")).toBeInTheDocument();
    expect(within(read).queryByText("only in this session")).toBeNull();
    const here = must(
      screen.getByRole("heading", { name: "Only in this session" }).parentElement?.parentElement,
      "side",
    );
    expect(here).toHaveTextContent("Files (1)src/total.py");
    expect(here).toHaveTextContent("Symbols (1)sym:cart.total");
    const there = must(
      screen.getByRole("heading", { name: "Only in sess-other-0" }).parentElement?.parentElement,
      "side",
    );
    expect(there).toHaveTextContent("Files (12)");
    expect(within(there).queryByText("src/other11.py")).toBeNull();
    await user.click(within(there).getByRole("button", { name: "Show all 12" }));
    expect(within(there).getByText("src/other11.py")).toBeInTheDocument();

    const length = window.history.length;
    await user.click(screen.getByRole("button", { name: "Stop comparing" }));
    expect(window.location.search).toBe(`?session=${SESSION}&hours=48`);
    expect(window.history.length).toBe(length);
    await waitFor(() => expect(askedTimeline().at(-1)).toMatchObject({ compare_with: "" }));
  });

  it("opens the compared session with the way back to this one", async () => {
    const user = userEvent.setup();
    show(`/repositories?session=${SESSION}&compare=sess-other-0002`);
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Open sess-other-0" }));
    expect(navigate).toHaveBeenCalledWith("code", {
      query: { session: "sess-other-0002", hours: "720" },
      back: "session sess-0001-aa",
    });
  });

  it("draws a compare only from the read made with it, and names the window it read", async () => {
    const user = userEvent.setup();
    const next = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(
        timeline(
          STEPS.map((s, i) => ({ ...s, only_here: i === 0 })),
          {
            compare: {
              session_id: "sess-other-0002",
              only_here: { paths: ["src/total.py"], symbols: [] },
              only_there: { paths: ["src/other.py"], symbols: [] },
            },
          },
        ),
      )
      .mockReturnValueOnce(next.promise);
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    show(`/repositories?session=${SESSION}&compare=sess-other-0002&hours=48`);
    expect(await screen.findByRole("heading", { name: "Only in sess-other-0" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Compare with…" }));
    const dialog = screen.getByRole("dialog", { name: "Compare with another session" });
    await user.type(within(dialog).getByRole("textbox", { name: "Session id" }), "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    // Until the pasted session's read lands, the steps on screen are another compare's.
    expect(screen.getByText("Compared with sess-pasted-")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Only in / })).toBeNull();
    expect(screen.queryByText(/nothing is compared/)).toBeNull();
    expect(screen.queryByText("only in this session")).toBeNull();
    await next.land(timeline(STEPS));
    expect(
      await screen.findByText(
        "No step of sess-pasted- is recorded in the repositories you can read in the last 2 days, so nothing is compared.",
      ),
    ).toBeInTheDocument();
  });

  it("reads a failed compare again at Try again, and draws the compare from that read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockResolvedValueOnce(
        timeline(STEPS, {
          compare: {
            session_id: "sess-pasted-1",
            only_here: { paths: ["src/total.py"], symbols: [] },
            only_there: { paths: ["src/other.py"], symbols: [] },
          },
        }),
      );
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    show(`/repositories?session=${SESSION}&hours=48`);
    await screen.findByText("4 steps", { exact: false });
    await user.click(screen.getByRole("button", { name: "Compare with…" }));
    const dialog = screen.getByRole("dialog", { name: "Compare with another session" });
    await user.type(within(dialog).getByRole("textbox", { name: "Session id" }), "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(await screen.findByText(/^Showing the last read; couldn't refresh the session: /)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Only in / })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(askedTimeline()).toHaveLength(3);
    expect(askedTimeline()[2]).toEqual(askedTimeline()[1]);
    expect(askedTimeline()[2]).toMatchObject({ compare_with: "sess-pasted-1", since_hours: 48 });
    expect(await screen.findByRole("heading", { name: "Only in sess-pasted-" })).toBeInTheDocument();
    expect(screen.queryByText(/couldn't refresh the session/)).toBeNull();
  });

  it("offers Load more only on the read the address names, and loads the new read's next page", async () => {
    const user = userEvent.setup();
    const next = pending<CodeSessionTimeline>();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c-compared" }))
      .mockReturnValueOnce(next.promise)
      .mockResolvedValueOnce(timeline(STEPS.slice(2), { total_steps: 4 }));
    show(`/repositories?session=${SESSION}&compare=sess-other-0002`);
    expect(await screen.findByText("2 of 4 steps")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Stop comparing" }));
    // The cursor on screen is bound to the compare the page has left.
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await next.land(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c-alone" }));
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows(steps())).toHaveLength(4));
    expect(askedTimeline()).toHaveLength(3);
    expect(askedTimeline()[2]).toMatchObject({ compare_with: "", cursor: "c-alone" });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("offers to look back 180 days when nothing is recorded for the session", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([]));
    const { container } = show();
    expect(await screen.findByText("No code lookups to show")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Nothing is recorded for this session in the repositories you can read in the last 30 days. You see your own sessions; a repository's maintainers see everyone's.",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Look back 180 days" }));
    await waitFor(() => expect(askedTimeline().at(-1)).toMatchObject({ since_hours: 4320 }));
    expect(window.location.search).toBe(`?session=${SESSION}&hours=4320`);
    expect(await screen.findByText(/in the last 180 days\./)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Look back 180 days" })).toBeNull();
  });

  it("says when the deployment records no code lookups", async () => {
    vi.mocked(codeSessionTimeline).mockResolvedValue(timeline([], { empty_reason: "trace_log_off" }));
    show();
    expect(await screen.findByText("Code lookups are not recorded here")).toBeInTheDocument();
  });

  it("says a session cut at 5,000 steps is, and loads the next page by its cursor", async () => {
    const user = userEvent.setup();
    vi.mocked(codeSessionTimeline)
      .mockResolvedValueOnce(timeline(STEPS.slice(0, 2), { total_steps: 4, next_cursor: "c2", truncated: true }))
      .mockResolvedValueOnce(timeline(STEPS.slice(2), { total_steps: 4 }));
    show();
    expect(await screen.findByText("More than 5,000 steps.")).toBeInTheDocument();
    expect(screen.getByText("2 of 4 steps")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(rows(steps())).toHaveLength(4));
    expect(askedTimeline()[1]).toMatchObject({ cursor: "c2", session_id: SESSION });
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("goes back to the place it was opened from, else to Repositories", async () => {
    const user = userEvent.setup();
    const back = vi.spyOn(window.history, "back").mockImplementation(() => {});
    show(`/repositories?session=${SESSION}`, { loomBack: "Agent use of acme/app" });
    await user.click(await screen.findByRole("button", { name: "Back to Agent use of acme/app" }));
    expect(back).toHaveBeenCalled();
    cleanup();

    show();
    await user.click(await screen.findByRole("button", { name: "Back to Repositories" }));
    expect(navigate).toHaveBeenCalledWith("code", { query: {} });
  });

  it("says a server that does not show timelines does not", async () => {
    vi.mocked(codeSessionTimeline).mockRejectedValue(new ApiError({ status: 404, code: "NOT_FOUND" }));
    show();
    expect(await screen.findByText("This server does not show session timelines yet.")).toBeInTheDocument();
  });
});

describe("Compare with…", () => {
  const own = sessionRow({ session_id: "sess-own-0009", own: true, actor: "me@acme.dev", checked: 3 });
  const other = sessionRow({
    session_id: "sess-lee-0010",
    actor: "lee@acme.dev",
    namespaces: ["code-app-dev", "code-app"],
    first_ts: "2026-11-01T12:00:00Z",
  });

  async function openDialog(user: ReturnType<typeof userEvent.setup>) {
    show();
    await user.click(await screen.findByRole("button", { name: "Compare with…" }));
    return screen.getByRole("dialog", { name: "Compare with another session" });
  }

  it("lists this repository's sessions, or every one the caller reads, never this one", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(
      sessionsPage([own, other, sessionRow({ session_id: SESSION })], { next_cursor: "c2" }),
    );
    const dialog = await openDialog(user);
    await within(dialog).findByRole("button", { name: /^you · Claude Code · main · / });
    expect(askedSessions()[0]).toEqual({ org: "dev", namespace: "code-app", since_days: 28 });
    expect(
      within(dialog).getByRole("button", { name: /^lee@acme\.dev · Claude Code · dev \+1 · / }),
    ).toBeInTheDocument();
    expect(within(dialog).getAllByRole("button", { name: / checked$/ })).toHaveLength(2);

    await user.click(within(dialog).getByRole("button", { name: "Load more" }));
    expect(askedSessions()[1]).toMatchObject({ cursor: "c2", namespace: "code-app" });

    await user.click(within(dialog).getByRole("button", { name: "Repositories" }));
    await user.click(must(document.querySelector<HTMLElement>('[cui-select-item][data-value="all"]'), "all"));
    await waitFor(() => expect(askedSessions().at(-1)).toEqual({ org: "dev", namespace: "", since_days: 28 }));
    expect(
      await within(dialog).findByRole("button", { name: /^you · Claude Code · acme\/app @ main · / }),
    ).toBeInTheDocument();
  });

  it("filters the loaded sessions by person or branch without a read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([own, other]));
    const dialog = await openDialog(user);
    await within(dialog).findByRole("button", { name: /^you · / });
    await user.type(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }), "DEV");
    expect(within(dialog).queryByRole("button", { name: /^you · / })).toBeNull();
    expect(within(dialog).getByRole("button", { name: /^lee@acme\.dev · / })).toBeInTheDocument();
    await user.clear(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }));
    await user.type(within(dialog).getByRole("textbox", { name: "Filter by person or branch" }), "nobody");
    expect(within(dialog).getByText("No loaded session matches; load more or paste a session id.")).toBeInTheDocument();
    expect(askedSessions()).toHaveLength(1);
  });

  it("compares with a picked session and widens the window to reach its start", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([own, other]));
    const dialog = await openDialog(user);
    await user.click(await within(dialog).findByRole("button", { name: /^lee@acme\.dev · / }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(window.location.search).toBe(`?session=${SESSION}&compare=sess-lee-0010&hours=937`);
    await waitFor(() =>
      expect(askedTimeline().at(-1)).toMatchObject({ compare_with: "sess-lee-0010", since_hours: 937 }),
    );
    // 937 hours read as whole days, rounded down.
    expect(
      await screen.findByText(
        "No step of sess-lee-001 is recorded in the repositories you can read in the last 39 days, so nothing is compared.",
      ),
    ).toBeInTheDocument();
  });

  it("refuses a pasted id the timeline would refuse, and compares with a good one", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([]));
    const dialog = await openDialog(user);
    expect(
      await within(dialog).findByText("No other session in the last 28 days; paste a session id."),
    ).toBeInTheDocument();
    const field = within(dialog).getByRole("textbox", { name: "Session id" });
    await user.type(field, "not a session");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(field).toHaveAccessibleDescription(
      "A session id is 1 to 128 letters, digits, underscores, dots, colons or hyphens.",
    );
    await user.clear(field);
    await user.type(field, "sess-pasted-1");
    await user.click(within(dialog).getByRole("button", { name: "Compare" }));
    expect(window.location.search).toBe(`?session=${SESSION}&compare=sess-pasted-1`);
  });

  it("clears a failed Load more once the next one loads", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions)
      .mockResolvedValueOnce(sessionsPage([own], { next_cursor: "c2" }))
      .mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }))
      .mockResolvedValueOnce(sessionsPage([other]));
    const dialog = await openDialog(user);
    await user.click(await within(dialog).findByRole("button", { name: "Load more" }));
    expect(await within(dialog).findByText(/^Couldn't load more sessions: /)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Load more" }));
    expect(await within(dialog).findByRole("button", { name: /^lee@acme\.dev · / })).toBeInTheDocument();
    expect(within(dialog).queryByText(/^Couldn't load more sessions: /)).toBeNull();
  });

  it("offers the pasted id when the sessions cannot be read", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    const dialog = await openDialog(user);
    expect(
      await within(dialog).findByText(/^Paste a session id instead; couldn't load sessions: /),
    ).toBeInTheDocument();
    expect(within(dialog).getByRole("textbox", { name: "Session id" })).toBeInTheDocument();
  });
});
