import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Coverage, SearchHit } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { RecallLab } from "./RecallLab";

// Recall with a time in the address: the search carries the time fields and makes no
// read of today's text, each hit says what matched it and what happened to its key since,
// and an answer without `coverage` is an error, never shown as the hits of then.

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    searchMemory: vi.fn(),
    listMemories: vi.fn(async () => ({ entries: [], total: 0, today: 0, truncated: false })),
    listSearchTraceLog: vi.fn(async () => ({ rows: [] })),
    namespaceHistoryCoverage: vi.fn(async () => {
      throw new Error("no statement");
    }),
    isAuthDisabled: () => false,
  };
});
import { listMemories, searchMemory } from "../api";

const COVERAGE: Coverage = {
  clock: "both",
  known_as_of: "2030-01-01T09:00:00Z",
  as_of: "2029-06-01T00:00:00Z",
  namespace: "team",
  complete: true,
  kinds: [{ kind: "memory", level: "exact" }],
  todays: ["ranking", "vectors", "access"],
  gaps: [],
  summary: "Record time 2030-01-01T09:00:00Z in team: complete. Only this namespace was searched.",
};

const hit = (key: string, more: Partial<SearchHit> = {}): SearchHit => ({
  memory_key: key,
  memory_type: "semantic",
  content_excerpt: `text of ${key} then`,
  distance: 0.2,
  similarity: 0.8,
  rank_score: 0.03,
  confidence: 1,
  agent: "bot",
  user_id: "-",
  session_id: "-",
  matched_on: "vector",
  recorded_at: "2029-12-30T10:00:00Z",
  since: "current",
  ...more,
});

const HITS = [
  hit("deploy/window"),
  hit("deploy/owner", {
    matched_on: "words",
    since: "changed",
    distance: 1,
    similarity: 0,
    recorded_at: "2029-12-29T08:00:00Z",
  }),
  hit("vault/code", { matched_on: "words", since: "changed", withheld: "refused", content_excerpt: "" }),
];

function at(search: string) {
  window.history.replaceState(null, "", `/recall${search}`);
}

async function score(text = "deploy") {
  fireEvent.change(screen.getByLabelText("Recall query"), { target: { value: text } });
  return screen.findByRole("table", { name: "Recall scores" });
}

describe("Recall at another time", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetNamespaceRoleCache();
    vi.mocked(searchMemory).mockResolvedValue({ results: HITS, embedding_model: "m", coverage: COVERAGE });
    useStore.setState({
      authed: true,
      whoami: { authenticated: true, subject: "v", org: "dev", roles: ["VIEWER"], namespaces: ["team"] },
      myNamespaces: [{ namespace: "team", role: "viewer", status: "active", kind: "memory" } as never],
      identity: { org: "dev", namespace: "team", agent: "loom-ui" },
      view: "recall",
      recallRunFilter: null,
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    window.history.replaceState(null, "", "/");
    useStore.setState({ identity: null, inspectedMemoryKey: null, whoami: null, myNamespaces: null });
  });

  it("searches with the address's time fields and reads no keyword list of today's text", async () => {
    at("?known_as_of=2030-01-01T09:00:00Z&as_of=2029-06-01");
    render(<RecallLab />);
    await score();
    const [identity, query, opts] = vi.mocked(searchMemory).mock.calls[0] ?? [];
    expect(identity).toMatchObject({ org: "dev", namespace: "team" });
    expect(query).toBe("deploy");
    expect(opts).toMatchObject({ known_as_of: "2030-01-01T09:00:00Z", as_of: "2029-06-01", legs: ["memory"] });
    // `explain` shapes today's ranking and is not read at another time: it is not sent.
    expect(opts?.explain).toBeUndefined();
    expect(listMemories).not.toHaveBeenCalled();
    expect(screen.getByText(COVERAGE.summary)).toBeInTheDocument();
    expect(screen.getByText(/What this namespace held at the time chosen/)).toBeInTheDocument();
  });

  it("sends one time field when the address names one, and none with no time", async () => {
    at("?as_of=2029-06-01");
    render(<RecallLab />);
    await score();
    const [, , opts] = vi.mocked(searchMemory).mock.calls[0] ?? [];
    expect(opts).toMatchObject({ as_of: "2029-06-01" });
    expect(opts?.known_as_of).toBeUndefined();
    cleanup();

    vi.clearAllMocks();
    vi.mocked(searchMemory).mockResolvedValue({ results: [hit("deploy/window")], embedding_model: "m" });
    at("");
    render(<RecallLab />);
    await score();
    const [, , today] = vi.mocked(searchMemory).mock.calls[0] ?? [];
    expect(today?.known_as_of).toBeUndefined();
    expect(today?.as_of).toBeUndefined();
    expect(today).toMatchObject({ explain: true });
    expect(listMemories).toHaveBeenCalledTimes(1);
  });

  it("marks each hit with what matched it, what happened since and when it was recorded", async () => {
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    const table = await score();
    const [, meaning, words, withheld] = within(table).getAllByRole("row");
    expect(within(meaning).getByText("by meaning")).toBeInTheDocument();
    expect(within(meaning).getByText("unchanged since")).toBeInTheDocument();
    expect(within(meaning).getByText("recorded 2029-12-30T10:00:00Z")).toBeInTheDocument();
    expect(within(meaning).getByText("text of deploy/window then")).toBeInTheDocument();
    expect(within(meaning).getByText("0.800")).toBeInTheDocument();

    expect(within(words).getByText("by words")).toBeInTheDocument();
    expect(within(words).getByText("changed since")).toBeInTheDocument();
    expect(within(words).getByText("recorded 2029-12-29T08:00:00Z")).toBeInTheDocument();
    // A hit matched by its words has no measured similarity.
    expect(within(words).queryByText("0.000")).not.toBeInTheDocument();

    // A withheld hit shows why, and no text.
    expect(within(withheld).getByText("The text matches a deletion and is not shown.")).toBeInTheDocument();
    expect(within(withheld).queryByText(/text of vault\/code/)).not.toBeInTheDocument();
    expect(screen.queryByText("keyword match")).not.toBeInTheDocument();
  });

  it("says in the popover that the ranking and the vectors are today's", async () => {
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    await score();
    await userEvent.setup().click(screen.getByRole("button", { name: "What is covered" }));
    expect(
      await screen.findByText("Today's, not of the time asked: the ranking, the vectors, the access check."),
    ).toBeInTheDocument();
  });

  it("says of a search cut short that more may exist, not that a key has too many versions", async () => {
    // A search lists `cut` when candidates ran out or the query could not be embedded:
    // no key's version count is involved.
    vi.mocked(searchMemory).mockResolvedValue({
      results: HITS,
      embedding_model: "m",
      coverage: { ...COVERAGE, complete: false, gaps: [{ kind: "memory", reason: "cut" }] },
    });
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    await score();
    expect(within(screen.getByTestId("past-time-coverage")).getByText("incomplete")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "1 gap" }));
    expect(
      await screen.findByText("The read did not take everything that may answer, so more may exist."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/more versions than one read counts/)).not.toBeInTheDocument();
  });

  it("says which kind a search cut short may miss, the private rows or the shared copies", async () => {
    // A search lists `cut` for each kind whose candidates may be missing.
    vi.mocked(searchMemory).mockResolvedValue({
      results: HITS,
      embedding_model: "m",
      coverage: {
        ...COVERAGE,
        complete: false,
        gaps: [
          { kind: "memory", reason: "cut" },
          { kind: "shared", reason: "cut" },
        ],
      },
    });
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    await score();
    await userEvent.setup().click(screen.getByRole("button", { name: "2 gaps" }));
    const gaps = within(await screen.findByRole("list", { name: "What the answer may leave out" }));
    expect(gaps.getByText("The read did not take everything that may answer, so more may exist.")).toBeInTheDocument();
    expect(
      gaps.getByText("The read did not take every shared copy that may answer, so more may exist."),
    ).toBeInTheDocument();
  });

  it("labels a shared copy, says what happened to it since, and counts the copies left out", async () => {
    vi.mocked(searchMemory).mockResolvedValue({
      results: [
        hit("deploy/window"),
        hit("team/runbook", { agent: "_shared", since: "current" }),
        hit("team/oncall", { agent: "_shared", matched_on: "words", since: "changed" }),
        hit("team/retired", { agent: "_shared", matched_on: "words", since: "deleted" }),
      ],
      embedding_model: "m",
      coverage: {
        ...COVERAGE,
        complete: false,
        kinds: [
          { kind: "memory", level: "exact" },
          { kind: "shared", level: "exact" },
        ],
        gaps: [
          { kind: "shared", reason: "before_retained_history", count: 3 },
          { kind: "shared", reason: "pending", count: 1 },
        ],
      },
    });
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    const table = await score();
    const [, own, current, changed, demoted] = within(table).getAllByRole("row");
    // A row of the caller's own identity is no shared copy and keeps its own words.
    expect(within(own).queryByText("Shared copy")).not.toBeInTheDocument();
    expect(within(own).getByText("unchanged since")).toBeInTheDocument();
    expect(within(current).getByText("Shared copy")).toBeInTheDocument();
    expect(within(current).getByText("current")).toBeInTheDocument();
    expect(within(changed).getByText("Shared copy")).toBeInTheDocument();
    expect(within(changed).getByText("changed since")).toBeInTheDocument();
    expect(within(demoted).getByText("Shared copy")).toBeInTheDocument();
    expect(within(demoted).getByText("demoted since")).toBeInTheDocument();

    await userEvent.setup().click(screen.getByRole("button", { name: "2 gaps" }));
    const gaps = within(await screen.findByRole("list", { name: "What the answer may leave out" }));
    expect(
      gaps.getByText("Shared copies promoted before their history was kept are not shown. (3)"),
    ).toBeInTheDocument();
    expect(gaps.getByText("Shared copies still arriving in the history are not shown. (1)")).toBeInTheDocument();
  });

  it("shows an error, and no hit, when the answer carries no coverage", async () => {
    vi.mocked(searchMemory).mockResolvedValue({ results: [hit("todays/row")], embedding_model: "m" });
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    fireEvent.change(screen.getByLabelText("Recall query"), { target: { value: "deploy" } });
    expect(await screen.findByText(/The server did not answer for the time asked/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Recall scores" })).not.toBeInTheDocument();
    expect(screen.queryByText("todays/row")).not.toBeInTheDocument();
  });

  it("drops the hits of one time when another is chosen, and searches again", async () => {
    at("?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    await score();
    fireEvent.click(screen.getByRole("button", { name: "Today" }));
    // The rows of then go at once: none reads as a row of today.
    expect(screen.queryByText("by meaning")).not.toBeInTheDocument();
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    const [, , opts] = vi.mocked(searchMemory).mock.calls[1] ?? [];
    expect(opts?.known_as_of).toBeUndefined();
    expect(opts).toMatchObject({ explain: true });
  });
});
