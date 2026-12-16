import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary } from "../../api";
import { codeAgentSessions, type CodeAgentSessions } from "../../api/agentUse";
import { ApiError } from "../../lib/errors";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { sessionRow, sessionsPage } from "../../test/agentUse";
import { codeRepoFixture } from "../../test/codeRepos";
import { must } from "../../test/must";
import { act, cleanup, render, screen, waitFor, within } from "../../test/rtl";
import { AgentSessions } from "./AgentSessions";

// The Agent use tab's sessions: the ones the caller may see, read with the tab's filters a page
// at a time; a row opens the session's timeline, and two checked rows open it compared.

vi.mock("../../api/agentUse", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/agentUse")>()),
  codeAgentSessions: vi.fn(),
}));

const MAIN: CodeRepoSummary = { ...codeRepoFixture, namespace: "code-app", repo: "acme/app", branch: "main" };
const DEV: CodeRepoSummary = { ...MAIN, namespace: "code-app-dev", branch: "dev" };
const NOW = new Date("2026-12-10T12:00:00Z");

const mine = sessionRow({
  session_id: "sess-mine-0001-xyz",
  own: true,
  actor: "me@acme.dev",
  first_ts: "2026-12-10T10:30:00Z",
  last_ts: "2026-12-10T11:50:00Z",
  namespaces: ["code-app", "code-app-dev"],
  checked: 12,
  answered: 9,
  re_ran: 1,
  worked_around: 2,
  mcp_calls: 4,
});
const dana = sessionRow({
  session_id: "sess-dana-0002-xyz",
  first_ts: "2026-12-08T12:00:00Z",
  last_ts: "2026-12-09T12:00:00Z",
  client: "codex",
});
const lee = sessionRow({ session_id: "sess-lee-0003-xyz", actor: "lee@acme.dev" });

const navigate = vi.fn();
const asked = () => vi.mocked(codeAgentSessions).mock.calls.map(([q]) => q);

function show(over: Partial<Parameters<typeof AgentSessions>[0]> = {}) {
  const props = {
    repo: MAIN,
    siblings: [MAIN, DEV],
    scopeNs: "code-app",
    branch: "",
    days: 28,
    client: "",
    refresh: 0,
    onDays: vi.fn(),
    ...over,
  };
  return { ...render(<AgentSessions {...props} />), props };
}

const checkbox = (name: RegExp) => screen.getByRole("checkbox", { name });
const openButton = (id: string) =>
  must(document.querySelector<HTMLElement>(`[data-focus-key="code-session:${id}"]`), id);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: NOW });
  navigate.mockReset();
  useStore.setState({ navigate });
  vi.mocked(codeAgentSessions)
    .mockReset()
    .mockResolvedValue(sessionsPage([mine, dana, lee]));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("the session list", () => {
  it("reads the repository's sessions with the tab's filters and leads each row with its id", async () => {
    const { container } = show({ branch: "code-app-dev", days: 90, client: "codex" });
    const row = await screen.findByRole("button", { name: /^Open the session of you, Claude Code, last active/ });
    expect(asked()).toEqual([
      { org: "dev", namespace: "code-app", branch: "code-app-dev", since_days: 90, client: "codex" },
    ]);
    // The key leads, cut to 12, in mono.
    const id = must(row.querySelector("code"), "the id");
    expect(id).toHaveTextContent(/^sess-mine-00$/);
    expect(id).toHaveClass("font-mono", "text-xs");
    expect(row).toHaveTextContent("12 checked · 9 answered · 3 re-ran or worked around · 4 code tool calls");
    expect(screen.getByText("As a maintainer, you see everyone's sessions.")).toBeInTheDocument();
    expect(screen.getByText("main, dev")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names the caller's own sessions you, anyone else's by name", async () => {
    show();
    const box = await screen.findByRole("checkbox", { name: /^Select the session of you, Claude Code, last active / });
    expect(box).toBeInTheDocument();
    const own = must(box.closest<HTMLElement>(".list-row"), "row");
    expect(within(own).getByText("you")).toBeInTheDocument();
    const other = must(
      checkbox(/^Select the session of dana@acme\.dev, Codex,/).closest<HTMLElement>(".list-row"),
      "row",
    );
    expect(within(other).getByText("dana@acme.dev")).toBeInTheDocument();
  });

  it("says whose sessions a reader who maintains nothing sees, and none of theirs", async () => {
    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([mine], { visible: "own" }));
    show();
    expect(
      await screen.findByText(
        "You see your own sessions. The counts above include everyone's; this repository's maintainers see every session.",
      ),
    ).toBeInTheDocument();
    cleanup();

    vi.mocked(codeAgentSessions).mockResolvedValue(
      sessionsPage([], { visible: "own", empty_reason: "no_own_sessions" }),
    );
    show();
    expect(
      await screen.findByText("None of your sessions in this window. A maintainer of this repository sees everyone's."),
    ).toBeInTheDocument();
    cleanup();

    vi.mocked(codeAgentSessions).mockResolvedValue(sessionsPage([], { empty_reason: "no_hook_events" }));
    show();
    expect(await screen.findByText("No session in this window.")).toBeInTheDocument();
  });

  it("opens a session's timeline with Enter, from its first activity, with the way back to the tab", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("As a maintainer, you see everyone's sessions.");
    act(() => openButton(mine.session_id).focus());
    await user.keyboard("{Enter}");
    expect(navigate).toHaveBeenCalledWith("code", {
      query: { session: "sess-mine-0001-xyz", hours: "3" },
      back: "Agent use of acme/app",
      focusKey: "code-session:sess-mine-0001-xyz",
    });
  });

  it("toggles a row's checkbox with Space, not opening it", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("As a maintainer, you see everyone's sessions.");
    act(() => openButton(dana.session_id).focus());
    await user.keyboard(" ");
    expect(checkbox(/^Select the session of dana/)).toBeChecked();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("compares exactly two sessions, the first in list order compared with the second", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("As a maintainer, you see everyone's sessions.");
    await user.click(checkbox(/^Select the session of dana/));
    const compare = () => screen.getByRole("button", { name: "Compare" });
    expect(compare()).toHaveAttribute("aria-disabled", "true");
    expect(compare()).toHaveAccessibleDescription("Select two sessions to compare.");
    await user.click(checkbox(/^Select the session of you/));
    await user.click(checkbox(/^Select the session of lee/));
    expect(compare()).toHaveAttribute("aria-disabled", "true");
    await user.click(checkbox(/^Select the session of lee/));
    expect(compare()).not.toHaveAttribute("aria-disabled");
    await user.click(compare());
    // The larger window of the two: dana's session began 48 hours ago.
    expect(navigate).toHaveBeenCalledWith("code", {
      query: { session: "sess-mine-0001-xyz", compare: "sess-dana-0002-xyz", hours: "49" },
      back: "Agent use of acme/app",
      focusKey: "code-session:sess-mine-0001-xyz",
    });
  });

  it("loads the next page by its cursor and appends it", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions)
      .mockResolvedValueOnce(sessionsPage([mine, dana], { next_cursor: "c2" }))
      .mockResolvedValueOnce(sessionsPage([lee]));
    show();
    expect(await screen.findByText("2 sessions, more below")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("3 sessions");
    expect(asked()[1]).toMatchObject({ cursor: "c2", namespace: "code-app" });
    expect(screen.getAllByRole("checkbox").map((c) => c.getAttribute("aria-label")?.split(",")[0])).toEqual([
      "Select the session of you",
      "Select the session of dana@acme.dev",
      "Select the session of lee@acme.dev",
    ]);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("drops the loaded rows and the selection when a filter changes", async () => {
    const user = userEvent.setup();
    let answer: (v: CodeAgentSessions) => void = () => {};
    const { rerender, props } = show();
    await screen.findByText("3 sessions");
    await user.click(checkbox(/^Select the session of dana/));
    vi.mocked(codeAgentSessions).mockReturnValueOnce(new Promise((res) => (answer = res)));
    rerender(<AgentSessions {...props} client="codex" />);
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
    expect(asked()[1]).toMatchObject({ client: "codex" });
    await act(async () => answer(sessionsPage([dana, lee])));
    expect(checkbox(/^Select the session of dana/)).not.toBeChecked();
    expect(screen.queryByRole("button", { name: "Compare" })).toBeNull();
  });

  it("keeps the rows and the checked ones through a Refresh until its answer lands", async () => {
    const user = userEvent.setup();
    let answer: (v: CodeAgentSessions) => void = () => {};
    vi.mocked(codeAgentSessions).mockResolvedValueOnce(sessionsPage([mine, dana, lee], { next_cursor: "c2" }));
    const { rerender, props } = show();
    await screen.findByText("3 sessions, more below");
    await user.click(checkbox(/^Select the session of you/));
    await user.click(checkbox(/^Select the session of dana/));
    vi.mocked(codeAgentSessions).mockReturnValueOnce(new Promise((res) => (answer = res)));
    rerender(<AgentSessions {...props} refresh={1} />);
    await waitFor(() => expect(asked()).toHaveLength(2));
    expect(asked()[1]).toEqual(asked()[0]);
    expect(checkbox(/^Select the session of you/)).toBeChecked();
    expect(checkbox(/^Select the session of dana/)).toBeChecked();
    expect(screen.getByRole("button", { name: "Compare" })).not.toHaveAttribute("aria-disabled");
    expect(must(document.querySelector("section"), "the list")).toHaveAttribute("aria-busy", "true");
    // The cursor on screen is the read before's.
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    await act(async () => answer(sessionsPage([dana, lee])));
    // The checked row the answer no longer lists leaves the selection; the other stays checked.
    expect(screen.getAllByRole("checkbox")).toHaveLength(2);
    expect(screen.queryByRole("checkbox", { name: /^Select the session of you/ })).toBeNull();
    expect(checkbox(/^Select the session of dana/)).toBeChecked();
    expect(screen.getByRole("button", { name: "Compare" })).toHaveAttribute("aria-disabled", "true");
    expect(must(document.querySelector("section"), "the list")).not.toHaveAttribute("aria-busy");
  });

  it("keeps the rows when a Refresh answers that the server does not list sessions", async () => {
    const { rerender, props } = show();
    await screen.findByText("3 sessions");
    vi.mocked(codeAgentSessions).mockRejectedValueOnce(
      new ApiError({ status: 404, code: "NOT_FOUND", message: "Not Found" }),
    );
    rerender(<AgentSessions {...props} refresh={1} />);
    expect(await screen.findByText(/^Showing the last read; couldn't refresh the sessions: /)).toBeInTheDocument();
    expect(screen.getByText("3 sessions")).toBeInTheDocument();
    expect(screen.queryByText("This server does not list sessions yet.")).toBeNull();
    expect(must(document.querySelector("section"), "the list")).not.toHaveAttribute("aria-busy");
  });

  it("drops a Load more page of the read before a Refresh", async () => {
    const user = userEvent.setup();
    let page: (v: CodeAgentSessions) => void = () => {};
    vi.mocked(codeAgentSessions)
      .mockResolvedValueOnce(sessionsPage([mine], { next_cursor: "c2" }))
      .mockReturnValueOnce(new Promise((res) => (page = res)))
      .mockResolvedValueOnce(sessionsPage([lee]));
    const { rerender, props } = show();
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    rerender(<AgentSessions {...props} refresh={1} />);
    expect(await screen.findByText("1 session")).toBeInTheDocument();
    expect(asked()[2]).toEqual(asked()[0]);
    await act(async () => page(sessionsPage([dana])));
    expect(screen.getByText("1 session")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /^Select the session of dana/ })).toBeNull();
  });

  it("offers a shorter window when the list is too busy to read in time", async () => {
    const user = userEvent.setup();
    vi.mocked(codeAgentSessions).mockRejectedValue(
      new ApiError({ status: 422, code: "SCOPE_TOO_LARGE", message: "scope too large" }),
    );
    const { props } = show({ days: 180 });
    expect(await screen.findByText("Too much activity to report in time")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Last 28 days" }));
    expect(props.onDays).toHaveBeenCalledWith(28);
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(asked()).toHaveLength(2));
  });

  it("says a server that does not list sessions does not, with no error", async () => {
    vi.mocked(codeAgentSessions).mockRejectedValue(
      new ApiError({ status: 404, code: "NOT_FOUND", message: "Not Found" }),
    );
    show();
    expect(await screen.findByText("This server does not list sessions yet.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
