import { useEffect } from "react";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, HistoryCoverage } from "../api";
import { PastTimeControl, usePastTime } from "./PastTimeControl";

// The control asks what the namespace can answer for at the chosen time before the page
// reads any content, and shows that answer until the content's own block replaces it.

const calls: string[] = [];
let answer: HistoryCoverage | Error;

vi.mock("../api", async (original) => ({
  ...(await original<typeof import("../api")>()),
  namespaceHistoryCoverage: vi.fn(async (_org: string, _namespace: string, opts: Record<string, unknown>) => {
    calls.push(`coverage ${String(opts["known_as_of"] ?? "-")} ${String(opts["as_of"] ?? "-")}`);
    if (answer instanceof Error) throw answer;
    return answer;
  }),
}));

const MEMORY = { kind: "memory", level: "exact", retained_from: "2029-11-02T08:30:00Z", reason: null };
const KINDS = [
  MEMORY,
  { kind: "graph", level: "today_only", retained_from: null, reason: "the graph is read as projected today" },
  { kind: "documents", level: "none", retained_from: null, reason: "this kind is not read at a past time" },
];
const STATED: Coverage = {
  clock: "record",
  known_as_of: "2030-01-31T09:00:00Z",
  as_of: null,
  namespace: "team",
  complete: true,
  kinds: KINDS,
  gaps: [],
  summary: "Stated before any content.",
};
const EARLY: Coverage = {
  ...STATED,
  known_as_of: "2029-01-01T00:00:00Z",
  complete: false,
  gaps: [{ kind: "memory", reason: "before_retained_history", count: null }],
  summary: "Before the history kept.",
};

function Page({ content = null, scoped = true }: { content?: Coverage | null; scoped?: boolean }) {
  const [time, setTime] = usePastTime();
  // The page's own read of content, issued when a time is chosen.
  useEffect(() => {
    if (time.knownAsOf) calls.push(`content ${time.knownAsOf}`);
  }, [time.knownAsOf]);
  return (
    <PastTimeControl
      time={time}
      onChange={setTime}
      coverage={content}
      scope={scoped ? { org: "acme", namespace: "team" } : null}
    />
  );
}

beforeEach(() => {
  calls.length = 0;
  answer = { coverage: STATED, coverage_start: null, changes: null };
  window.history.replaceState({}, "", "/memories?known_as_of=2030-01-31T09%3A00%3A00Z");
});
afterEach(() => {
  cleanup();
  window.history.replaceState({}, "", "/");
});

describe("PastTimeControl with a namespace", () => {
  it("asks what can be answered before the page reads content, and shows that answer", async () => {
    render(<Page />);
    const line = within(await screen.findByTestId("past-time-coverage"));
    expect(calls).toEqual(["coverage 2030-01-31T09:00:00Z -", "content 2030-01-31T09:00:00Z"]);
    expect(line.getByText("Stated before any content.")).toBeInTheDocument();
    expect(line.getByText("complete")).toBeInTheDocument();
  });

  it("shows the content answer's own block once it arrives", async () => {
    const own = { ...STATED, kinds: [MEMORY], complete: false, summary: "The content answer." };
    const { rerender } = render(<Page />);
    await screen.findByText("Stated before any content.");
    rerender(<Page content={own} />);
    expect(screen.getByText("The content answer.")).toBeInTheDocument();
    expect(screen.queryByText("Stated before any content.")).toBeNull();
    expect(screen.getByText("incomplete")).toBeInTheDocument();
  });

  it("lists the kinds with their levels, and the gaps, in the popover", async () => {
    answer = { coverage: EARLY, coverage_start: null, changes: null };
    render(<Page />);
    const line = within(await screen.findByTestId("past-time-coverage"));
    await userEvent.click(line.getByRole("button", { name: "1 gap" }));
    const gaps = within(await screen.findByRole("list", { name: "What the answer may leave out" }));
    expect(gaps.getByText("The time asked is before the history this namespace keeps.")).toBeInTheDocument();
    const kinds = within(screen.getByRole("list", { name: "Kinds of content" }));
    expect(kinds.getByText("memory: as held then, kept from 2029-11-02T08:30:00Z")).toBeInTheDocument();
    expect(kinds.getByText("graph: today's state")).toBeInTheDocument();
    expect(kinds.getByText("documents: not read at another time")).toBeInTheDocument();
  });

  it("offers the earliest recorded time when the time asked is before the history kept", async () => {
    answer = { coverage: EARLY, coverage_start: null, changes: null };
    render(<Page />);
    const offer = within(await screen.findByTestId("past-time-earliest"));
    await userEvent.click(offer.getByRole("button", { name: "Earliest recorded: 2029-11-02T08:30:00Z" }));
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe("2029-11-02T08:30:00Z");
    expect(screen.getByLabelText("As recorded at")).toHaveValue("2029-11-02T08:30:00Z");
    await waitFor(() => expect(calls).toContain("coverage 2029-11-02T08:30:00Z -"));
  });

  it("offers the earliest time of the kind the gap names, on a read of one skill", async () => {
    // A read of one skill dates the skill and names memory at no level.
    const skill: Coverage = {
      ...EARLY,
      kinds: [
        { kind: "memory", level: "none", retained_from: null, reason: "this read answers one kind" },
        { kind: "skills", level: "exact", retained_from: "2029-12-05T10:00:00Z", reason: null },
      ],
      gaps: [{ kind: "skills", reason: "before_retained_history", count: null }],
    };
    render(<Page content={skill} scoped={false} />);
    const offer = within(await screen.findByTestId("past-time-earliest"));
    await userEvent.click(offer.getByRole("button", { name: "Earliest recorded: 2029-12-05T10:00:00Z" }));
    expect(new URLSearchParams(window.location.search).get("known_as_of")).toBe("2029-12-05T10:00:00Z");
  });

  it("offers no earliest time for shared copies older than their history, which are counted", async () => {
    // The gap with a count is listed at a time inside the history kept: it names the
    // copies promoted before the history began, not a time asked too early.
    const counted: Coverage = {
      ...STATED,
      complete: false,
      kinds: [...KINDS, { kind: "shared", level: "exact", retained_from: "2029-12-05T10:00:00Z", reason: null }],
      gaps: [{ kind: "shared", reason: "before_retained_history", count: 3 }],
    };
    render(<Page content={counted} scoped={false} />);
    await userEvent.click(await screen.findByRole("button", { name: "1 gap" }));
    const gaps = within(await screen.findByRole("list", { name: "What the answer may leave out" }));
    expect(
      gaps.getByText("Shared copies promoted before their history was kept are not shown. (3)"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("past-time-earliest")).not.toBeInTheDocument();
  });

  it("shows no sentence of its own when the server does not answer, or no namespace is named", async () => {
    answer = new Error("404");
    render(<Page />);
    await waitFor(() => expect(calls).toContain("coverage 2030-01-31T09:00:00Z -"));
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
    cleanup();
    calls.length = 0;
    render(<Page scoped={false} />);
    expect(calls).toEqual(["content 2030-01-31T09:00:00Z"]);
    expect(screen.queryByTestId("past-time-coverage")).toBeNull();
  });
});
