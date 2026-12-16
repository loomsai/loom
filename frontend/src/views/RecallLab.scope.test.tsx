import { cleanup, fireEvent, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry, SearchHit } from "../api";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { RecallLab } from "./RecallLab";

// The Recall scope picker: "This namespace" sends the request the page always sent, and
// "This and the ones you took up" adds `namespace_scope: "taken_up"` and shows the hits of
// `taken_up_results` under their namespaces, below the scores table.

const searchMemory = vi.fn();
const listMemories = vi.fn();
const sharedMine = vi.fn();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    searchMemory: (...args: unknown[]) => searchMemory(...args),
    listMemories: (...args: unknown[]) => listMemories(...args),
    listSearchTraceLog: vi.fn(async () => ({ rows: [] })),
    isAuthDisabled: () => false,
  };
});
vi.mock("../lib/sharedReads", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/sharedReads")>();
  return { ...actual, sharedMine: (...args: unknown[]) => sharedMine(...args) };
});

const FIRST = "This namespace";
const SECOND = "This and the ones you took up";
const TODAYS = { top_k: 50, explain: true, legs: ["memory"] };

const hit = (key: string, extra: Partial<SearchHit> = {}): SearchHit => ({
  memory_key: key,
  memory_type: "semantic",
  content_excerpt: `excerpt of ${key}`,
  distance: 0.2,
  similarity: 0.8123,
  rank_score: 0.9,
  confidence: 1,
  version_text: "v1",
  ...extra,
});

const theirs = (key: string, namespace: string, author: string | null | undefined, similarity = 0.7): SearchHit =>
  hit(key, { namespace, similarity, ...(author === undefined ? {} : { author }) });

const mine = (namespace: string, extra: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace,
  role: "viewer",
  status: "active",
  visibility: "private",
  kind: "memory",
  description: "",
  joined_at: null,
  is_new: false,
  ...extra,
});

/** An answer of the taken-up read: the home hit, and what the read of the others gave. */
const answer = (more: Record<string, unknown> = {}) => ({
  results: [hit("deploy_note")],
  embedding_model: "m",
  taken_up_results: [],
  namespaces_searched: ["ns", "team"],
  namespaces_skipped: [],
  retrieval_work: { taken_up_namespaces: 1 },
  ...more,
});

// Click UI's Select opens its options in a popover dialog, the last one open.
async function options() {
  await userEvent.click(screen.getByLabelText("Recall scope"));
  return (await screen.findAllByRole("dialog")).at(-1) as HTMLElement;
}

async function pick(label: string) {
  await userEvent.click(await within(await options()).findByText(label));
}

function ask(text = "deploy") {
  fireEvent.change(screen.getByLabelText("Recall query"), { target: { value: text } });
}

async function scores() {
  return screen.findByRole("table", { name: "Recall scores" });
}

async function region() {
  return screen.findByRole("region", { name: "From namespaces you took up" });
}

/** The arguments of a search call, without the abort signal and the request id listener. */
function sent(call: number) {
  const [identity, query, opts] = searchMemory.mock.calls[call];
  const { signal: _signal, onRequestId: _heard, ...rest } = opts;
  return { identity, query, opts: rest };
}

describe("Recall Lab: the scope picker", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.replaceState(null, "", "/recall");
    listMemories.mockResolvedValue({ entries: [], total: 0, today: 0, truncated: false });
    searchMemory.mockResolvedValue({ results: [hit("deploy_note")], embedding_model: "m" });
    sharedMine.mockResolvedValue([mine("ns", { in_sessions: true }), mine("team", { in_sessions: true })]);
    useStore.setState({
      authed: true,
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      view: "recall",
      recallRunFilter: null,
      inspectedMemoryKey: null,
    });
  });
  afterEach(() => {
    cleanup();
    window.history.replaceState(null, "", "/");
    useStore.setState({ identity: null, inspectedMemoryKey: null });
  });

  // Fails when the default value adds a scope, or any argument, to the page's request.
  it("the first value sends no scope", async () => {
    render(<RecallLab />);
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(FIRST);
    ask();
    await scores();
    expect(searchMemory).toHaveBeenCalledTimes(1);
    expect(sent(0)).toEqual({
      identity: { org: "dev", namespace: "ns", agent: "loom-ui" },
      query: "deploy",
      opts: TODAYS,
    });
    expect(screen.queryByRole("region", { name: "From namespaces you took up" })).toBeNull();
  });

  // Fails when the second value is not sent, or changes another argument or the keyword read.
  it("the second value sends the scope", async () => {
    searchMemory.mockResolvedValue(answer());
    render(<RecallLab />);
    ask();
    await scores();
    const keywordRead = listMemories.mock.calls[0];
    await pick(SECOND);
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    expect(sent(1)).toEqual({ ...sent(0), opts: { ...TODAYS, namespace_scope: "taken_up" } });
    await waitFor(() => expect(listMemories).toHaveBeenCalledTimes(2));
    const { signal: _a, ...first } = keywordRead[2];
    const { signal: _b, ...second } = listMemories.mock.calls[1][2];
    expect([listMemories.mock.calls[1][0], listMemories.mock.calls[1][1], second]).toEqual([
      keywordRead[0],
      keywordRead[1],
      first,
    ]);
  });

  // Fails when a hit is under the wrong heading or lacks its writer.
  it("taken-up hits show under their namespace heading with their author", async () => {
    searchMemory.mockResolvedValue(
      answer({
        taken_up_results: [
          theirs("deploy/day", "team", "ana@example.com", 0.9),
          theirs("billing/cutoff", "billing", "bo@example.com", 0.8),
          theirs("deploy/owner", "team", "cy@example.com", 0.7),
        ],
        namespaces_searched: ["ns", "team", "billing"],
        retrieval_work: { taken_up_namespaces: 2 },
      }),
    );
    const { container } = render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(await axeViolations(container)).toEqual([]);
    // The groups, in the order of their first hit.
    const headings = within(box)
      .getAllByRole("heading", { level: 4 })
      .map((h) => h.textContent);
    expect(headings).toHaveLength(2);
    expect(headings[0]).toContain("team");
    expect(headings[1]).toContain("billing");
    const team = within(box).getByRole("table", { name: "Hits from team" });
    expect(
      within(team)
        .getAllByRole("columnheader")
        .map((h) => h.textContent),
    ).toEqual(["Key", "Value", "Author", "Similarity"]);
    const teamRows = within(team).getAllByRole("row").slice(1);
    expect(teamRows).toHaveLength(2);
    expect(within(teamRows[0]).getByText("deploy/day")).toBeInTheDocument();
    expect(within(teamRows[0]).getByText("excerpt of deploy/day")).toBeInTheDocument();
    expect(within(teamRows[0]).getByText("ana@example.com")).toBeInTheDocument();
    expect(within(teamRows[0]).getByText("0.900")).toBeInTheDocument();
    expect(within(teamRows[1]).getByText("deploy/owner")).toBeInTheDocument();
    expect(within(teamRows[1]).getByText("cy@example.com")).toBeInTheDocument();
    const billing = within(box).getByRole("table", { name: "Hits from billing" });
    const billingRows = within(billing).getAllByRole("row").slice(1);
    expect(billingRows).toHaveLength(1);
    expect(within(billingRows[0]).getByText("billing/cutoff")).toBeInTheDocument();
    expect(within(billingRows[0]).getByText("bo@example.com")).toBeInTheDocument();
    // The home hit stays in the scores table and is in neither group.
    expect(within(await scores()).getByRole("button", { name: "deploy_note" })).toBeInTheDocument();
    expect(within(box).queryByText("deploy_note")).toBeNull();
  });

  // Fails when an empty or absent writer prints an empty cell.
  it("a hit with no writer says unknown", async () => {
    searchMemory.mockResolvedValue(
      answer({ taken_up_results: [theirs("deploy/day", "team", ""), theirs("deploy/owner", "team", undefined)] }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const rows = within(within(await region()).getByRole("table", { name: "Hits from team" }))
      .getAllByRole("row")
      .slice(1);
    expect(rows).toHaveLength(2);
    for (const row of rows) expect(within(row).getByText("unknown")).toBeInTheDocument();
  });

  // Fails when the value can be chosen with nothing taken up, or the reason is not shown.
  it("with no namespace taken up the value is disabled and says why", async () => {
    sharedMine.mockResolvedValue([mine("ns", { in_sessions: true }), mine("team", { in_sessions: false })]);
    const { container } = render(<RecallLab />);
    const why = await screen.findByText("You have taken up no other namespace");
    expect(screen.getByLabelText("Recall scope")).toHaveAttribute("aria-describedby", why.id);
    expect(await axeViolations(container)).toEqual([]);
    expect(sharedMine).toHaveBeenCalledWith("dev");
    const second = (await within(await options()).findByText(SECOND)).closest("[data-disabled]");
    expect(second).not.toBeNull();
    await userEvent.click(second as HTMLElement);
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(FIRST);
    ask();
    await scores();
    expect(sent(0).opts).toEqual(TODAYS);
  });

  // Fails when a taken-up collection counts as a memory namespace taken up: what a context
  // pack reads does not change with it.
  it("a taken-up collection leaves the value disabled", async () => {
    sharedMine.mockResolvedValue([
      mine("ns", { in_sessions: true }),
      mine("team", { in_sessions: false }),
      mine("col-handbook", { kind: "collection", in_sessions: true }),
    ]);
    render(<RecallLab />);
    expect(await screen.findByText("You have taken up no other namespace")).toBeInTheDocument();
    expect((await within(await options()).findByText(SECOND)).closest("[data-disabled]")).not.toBeNull();
  });

  // Fails when a value chosen before the list answered stays chosen once nothing is taken up.
  it("a chosen value that becomes disabled returns to this namespace", async () => {
    let answerMine: (rows: MyNamespaceEntry[]) => void = () => {};
    sharedMine.mockReturnValue(new Promise<MyNamespaceEntry[]>((resolve) => (answerMine = resolve)));
    render(<RecallLab />);
    await pick(SECOND);
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(SECOND);
    answerMine([mine("ns", { in_sessions: true }), mine("team", { in_sessions: false })]);
    await waitFor(() => expect(screen.getByLabelText("Recall scope")).toHaveTextContent(FIRST));
    expect(screen.getByText("You have taken up no other namespace")).toBeInTheDocument();
  });

  // Fails when a list that says nothing of take-up, or a failed list, disables the value.
  it("a list that states no in_sessions leaves the value enabled", async () => {
    sharedMine.mockResolvedValue([mine("ns"), mine("team", { in_sessions: null })]);
    searchMemory.mockResolvedValue(answer());
    const first = render(<RecallLab />);
    await waitFor(() => expect(sharedMine).toHaveBeenCalled());
    await pick(SECOND);
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(SECOND);
    expect(screen.queryByText("You have taken up no other namespace")).toBeNull();
    first.unmount();

    sharedMine.mockRejectedValue(new Error("list_mine failed"));
    render(<RecallLab />);
    await waitFor(() => expect(sharedMine).toHaveBeenCalledTimes(2));
    await pick(SECOND);
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(SECOND);
    expect(screen.queryByText("You have taken up no other namespace")).toBeNull();
  });

  // Fails when an empty list of taken-up hits shows nothing, or the words of another state:
  // the read of the other namespace ran (`taken_up_namespaces`), so its name in
  // `namespaces_searched` is not the deployment's default at work.
  it("no taken-up hit says so", async () => {
    searchMemory.mockResolvedValue(answer());
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(within(box).getByText("No match in the namespaces you took up.")).toBeInTheDocument();
    expect(within(box).queryByRole("table")).toBeNull();
    expect(within(box).queryByText(/This deployment searches every namespace/)).toBeNull();
  });

  // Fails when the namespaces after the third are not named.
  it("a namespace beyond the first three is named", async () => {
    searchMemory.mockResolvedValue(
      answer({
        taken_up_results: [theirs("deploy/day", "team", "ana@example.com")],
        namespaces_skipped: ["fourth", "fifth"],
      }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    expect(
      within(await region()).getByText(
        "Not searched: fourth, fifth. The search reads the first three namespaces you took up; switch to one to search it.",
      ),
    ).toBeInTheDocument();
  });

  // Fails when the home abstain notice hides the taken-up hits, or "Show anyway" is needed for them.
  it("the home verdict abstains and the taken-up hits still show", async () => {
    searchMemory.mockResolvedValue(
      answer({ abstain: true, taken_up_results: [theirs("deploy/day", "team", "ana@example.com")] }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(screen.getByText(/the search abstained on this query/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Recall scores" })).toBeNull();
    expect(within(box).getByRole("table", { name: "Hits from team" })).toBeInTheDocument();
    // The control acts on the scores table alone.
    await userEvent.click(screen.getByRole("button", { name: "Show 1 anyway" }));
    expect(await scores()).toBeInTheDocument();
    expect(within(await region()).getByRole("table", { name: "Hits from team" })).toBeInTheDocument();
  });

  // Fails when the home part has no candidate and the region is left out.
  it("no home candidate and the taken-up hits still show", async () => {
    searchMemory.mockResolvedValue(
      answer({ results: [], taken_up_results: [theirs("deploy/day", "team", "ana@example.com")] }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(screen.getByText("No candidates")).toBeInTheDocument();
    expect(within(box).getByRole("table", { name: "Hits from team" })).toBeInTheDocument();
  });

  // Fails when a row of another namespace offers the memory drawer, which reads this one.
  it("a key of another namespace is not a button", async () => {
    searchMemory.mockResolvedValue(
      answer({ taken_up_results: [theirs("deploy/day", "team", "ana@example.com", 0.7)] }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const table = within(await region()).getByRole("table", { name: "Hits from team" });
    expect(within(table).getByText("deploy/day")).toBeInTheDocument();
    expect(within(table).queryByRole("button")).toBeNull();
    await userEvent.click(within(table).getByText("deploy/day"));
    expect(useStore.getState().inspectedMemoryKey).toBeNull();
  });

  // Fails when a deployment whose default reads every namespace says nothing matched.
  it("a deployment that searches every namespace says where the hits are", async () => {
    searchMemory.mockResolvedValue(
      answer({ results: [hit("deploy_note"), hit("deploy/day", { namespace: "team" })], retrieval_work: {} }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(
      within(box).getByText(
        "This deployment searches every namespace you read by default: their hits are in the table above.",
      ),
    ).toBeInTheDocument();
    expect(within(box).queryByText("No match in the namespaces you took up.")).toBeNull();
  });

  // Fails when the region points at a scores table that is not on the page: one the home
  // verdict keeps folded, or one with no row.
  it("a deployment that searches every namespace points at the table only while it shows", async () => {
    searchMemory.mockResolvedValue(
      answer({ results: [hit("deploy/day", { namespace: "team" })], abstain: true, retrieval_work: {} }),
    );
    const first = render(<RecallLab />);
    await pick(SECOND);
    ask();
    expect(within(await region()).getByText("No match in the namespaces you took up.")).toBeInTheDocument();
    expect(screen.queryByText(/their hits are in the table above/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Show 1 anyway" }));
    await scores();
    expect(within(await region()).getByText(/their hits are in the table above/)).toBeInTheDocument();
    first.unmount();

    searchMemory.mockResolvedValue(answer({ results: [], retrieval_work: {} }));
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    expect(within(await region()).getByText("No match in the namespaces you took up.")).toBeInTheDocument();
    expect(screen.getByText("No candidates")).toBeInTheDocument();
    expect(screen.queryByText(/their hits are in the table above/)).toBeNull();
  });

  // Fails when the namespaces past the deployment's fan-out limit are explained by the
  // limit of three taken-up namespaces, which that deployment's search does not apply.
  it("a deployment that searches every namespace names the ones past its limit", async () => {
    searchMemory.mockResolvedValue(answer({ namespaces_skipped: ["ninth"], retrieval_work: {} }));
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const box = await region();
    expect(
      within(box).getByText(
        "Not searched: ninth. This deployment's search stops at its namespace limit; switch to one to search it.",
      ),
    ).toBeInTheDocument();
    expect(within(box).queryByText(/first three namespaces you took up/)).toBeNull();
  });

  // Fails when the picker keeps the second value, no second request without the scope is
  // sent, or the server's message is not shown.
  it("a refused value shows the reason and returns to this namespace", async () => {
    searchMemory.mockImplementation(async (_id: unknown, _q: unknown, opts: { namespace_scope?: string }) => {
      if (opts.namespace_scope)
        throw new ApiError({
          status: 422,
          message: "namespace_scope: Input should be 'this' or 'all_mine'",
          requestId: "req-7",
        });
      return { results: [hit("deploy_note")], embedding_model: "m" };
    });
    // A keyword row stands, so the refusal is told apart from a failed ranked search.
    listMemories.mockResolvedValue({
      entries: [
        {
          memory_key: "deploy_runbook",
          memory_type: "procedural",
          confidence: 1,
          version: 1,
          created_at: "2030-01-01T09:00:00Z",
          expires_at: null,
          pinned: false,
          tags: [],
          agent: "bot",
          value: "value of deploy_runbook",
          version_text: "v1",
        },
      ],
      total: 1,
      today: 0,
      truncated: false,
    });
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const notice = await screen.findByText(/This server does not take that scope/);
    expect(notice).toHaveTextContent("Input should be 'this' or 'all_mine'");
    expect(notice).toHaveTextContent("req-7");
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(FIRST);
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    expect(sent(0).opts).toEqual({ ...TODAYS, namespace_scope: "taken_up" });
    expect(sent(1).opts).toEqual(TODAYS);
    expect(within(await scores()).getByRole("button", { name: "deploy_note" })).toBeInTheDocument();
    expect(screen.queryByText(/Ranked search failed/)).toBeNull();
    expect(screen.queryByRole("region", { name: "From namespaces you took up" })).toBeNull();
    // The notice stays through a new query and leaves at the next change of the picker.
    ask("deploy lane");
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(3));
    expect(screen.getByText(/This server does not take that scope/)).toBeInTheDocument();
    await pick(SECOND);
    expect(screen.queryByText(/This server does not take that scope/)).toBeNull();
  });

  // Fails when a dropped namespace is not named, its note is reworded, or the notes are
  // joined into the sentence.
  it("a degraded answer names the namespace that was not read", async () => {
    searchMemory.mockResolvedValue(
      answer({
        taken_up_results: [theirs("deploy/day", "team", "ana@example.com")],
        degraded: ["memory.search: taken_up_namespace_dropped (billing)", "rerank: input_order_kept (ReadTimeout)"],
      }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    const shown = within(await region());
    expect(shown.getByText("Part of this answer is missing:")).toBeInTheDocument();
    // Each note is an item of its own, outside the sentence, since it names an operation.
    const notes = within(shown.getByRole("list")).getAllByRole("listitem");
    expect(notes.map((n) => n.textContent)).toEqual([
      "memory.search: taken_up_namespace_dropped (billing)",
      "rerank: input_order_kept (ReadTimeout)",
    ]);
  });

  // Fails when an answer that lands after the picker moved is drawn under the new value.
  it("an answer for the old scope is dropped", async () => {
    let land: (value: unknown) => void = () => {};
    searchMemory.mockImplementation((_id: unknown, _q: unknown, opts: { namespace_scope?: string }) =>
      opts.namespace_scope
        ? new Promise((resolve) => (land = resolve))
        : Promise.resolve({ results: [hit("home_only")], embedding_model: "m" }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(1));
    await pick(FIRST);
    expect(within(await scores()).getByRole("button", { name: "home_only" })).toBeInTheDocument();
    land(answer({ results: [hit("late_row")], taken_up_results: [theirs("deploy/day", "team", "ana@example.com")] }));
    await waitFor(() => expect(searchMemory.mock.calls[0][2].signal.aborted).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByRole("button", { name: "late_row" })).toBeNull();
    expect(screen.queryByRole("region", { name: "From namespaces you took up" })).toBeNull();
    expect(within(await scores()).getByRole("button", { name: "home_only" })).toBeInTheDocument();
  });

  // Fails when the old namespace's taken-up hits stay on screen under the new one.
  it("a change of namespace clears the taken-up hits and keeps the choice", async () => {
    searchMemory.mockImplementation(async (id: { namespace: string }) =>
      id.namespace === "other"
        ? new Promise(() => {})
        : answer({ taken_up_results: [theirs("deploy/day", "team", "ana@example.com")] }),
    );
    render(<RecallLab />);
    await pick(SECOND);
    ask();
    await region();
    useStore.setState({ identity: { org: "dev", namespace: "other", agent: "loom-ui" } });
    await waitFor(() => expect(screen.queryByRole("region", { name: "From namespaces you took up" })).toBeNull());
    expect(screen.getByLabelText("Recall scope")).toHaveTextContent(SECOND);
    await waitFor(() => expect(searchMemory).toHaveBeenCalledTimes(2));
    expect(sent(1).opts).toEqual({ ...TODAYS, namespace_scope: "taken_up" });
  });

  // Fails when a search at another time, which reads one namespace, is sent the scope.
  it("a search at another time reads this namespace alone", async () => {
    window.history.replaceState(null, "", "/recall?known_as_of=2030-01-01T09:00:00Z");
    render(<RecallLab />);
    expect(screen.getByText("A search at another time reads this namespace alone")).toBeInTheDocument();
    expect((await within(await options()).findByText(SECOND)).closest("[data-disabled]")).not.toBeNull();
    await userEvent.keyboard("{Escape}");
    ask();
    await waitFor(() => expect(searchMemory).toHaveBeenCalled());
    expect(sent(0).opts.namespace_scope).toBeUndefined();
  });
});
