import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { getSuiteAt, readSuiteResults, type SuiteCaseResult, type SuiteResults } from "../api/suiteResults";
import type { SuiteDetail } from "../api/suites";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { HeldSuiteCases, ProposalChecks, requiredHold } from "./SuiteChecksPanel";

// The Suite checks panel: what a proposal's review draws for each state of the results, in
// which order it lists the cases and when it draws nothing, and what it draws under the
// notice of a hold.

vi.mock("../api/suiteResults", () => ({ readSuiteResults: vi.fn(), getSuiteAt: vi.fn() }));

const SCOPE = { org: "acme", namespace: "team" };
const KEY = "billing/refund-window";
const HASH = "a".repeat(64);
const PASS_SAYS = "A pass says the candidate did not break these cases, and nothing about other questions.";

const SUITE: SuiteDetail = {
  found: true,
  revision: 5,
  memory_keys: [KEY],
  memory_key_prefixes: [],
  cases: [
    {
      case_id: "old-refund-window",
      kind: "must_not_state",
      prompt: "Is the refund window fourteen days?",
      expectation: "",
      withdrawn: "The refund window is fourteen days.",
      origin: [],
    },
    {
      case_id: "refund-window",
      kind: "expect",
      prompt: "How long does a customer have to ask for a refund?",
      expectation: "Thirty days from delivery.",
      withdrawn: "",
      origin: [{ namespace: "team", run_id: "run-41" }],
    },
  ],
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

/** One case of a result set. */
const result = (
  case_id: string,
  baseline: SuiteCaseResult["baseline"],
  candidate: SuiteCaseResult["candidate"],
  change: SuiteCaseResult["change"],
  kind: SuiteCaseResult["kind"] = "expect",
): SuiteCaseResult => ({ case_id, kind, baseline, candidate, change });

/** The read's answer for a covered key; with no case it holds no result set. */
function results(over: Partial<SuiteResults> = {}): SuiteResults {
  const cases = over.cases ?? [];
  return {
    covered: true,
    suite: "finance",
    revision: 5,
    state: "missing",
    passed: cases.filter((c) => c.candidate === "pass").length,
    failed: cases.filter((c) => c.candidate === "fail").length,
    unavailable: cases.filter((c) => c.candidate === "unavailable").length,
    runner: cases.length > 0 ? "process:sa:eval-job" : "",
    config: cases.length > 0 ? { model: "model-a", grader: "rubric" } : {},
    recorded_at: cases.length > 0 ? "2026-03-04T10:00:00.000Z" : null,
    earlier: 0,
    earlier_failed: 0,
    cases,
    kinds: { expect: 1, decline: 0, must_not_state: 1 },
    ...over,
  };
}

const NOT_COVERED = results({ covered: false, suite: "", revision: 0, state: "", kinds: {} });

/** The state the list served on the row: what a role below admin reads. */
const ROW = { suite: "finance", revision: 5, state: "failed", passed: 3, failed: 1, unavailable: 0 };

function signIn(role: "viewer" | "writer" | "admin") {
  useStore.setState({
    identity: { ...SCOPE, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: [role], is_service_account: false },
    myNamespaces: [{ namespace: "team", role, status: "active" } as never],
  });
}

/** Renders the panel over `answer`, or over the failure the read ends in. */
function show(answer: SuiteResults | Error) {
  if (answer instanceof Error) vi.mocked(readSuiteResults).mockRejectedValue(answer);
  else vi.mocked(readSuiteResults).mockResolvedValue(answer);
  return render(<ProposalChecks scope={SCOPE} memoryKey={KEY} contentSha256={HASH} checks={ROW} />);
}

/** Renders the panel over a read that is still out; `answer` and `refuse` end it. */
function showWaiting() {
  let answer: (results: SuiteResults) => void = () => {};
  let refuse: (error: Error) => void = () => {};
  vi.mocked(readSuiteResults).mockReturnValue(
    new Promise<SuiteResults>((resolve, reject) => {
      answer = resolve;
      refuse = reject;
    }),
  );
  const { container } = render(<ProposalChecks scope={SCOPE} memoryKey={KEY} contentSha256={HASH} checks={ROW} />);
  return { container, answer, refuse };
}

/** The panel once its read has answered with a covering suite. */
async function covered(): Promise<HTMLElement> {
  // The heading that names the region is drawn with the answer.
  const panel = await screen.findByRole("region", { name: "Suite checks" });
  await within(panel).findByText("finance");
  return panel;
}

/** The table row of case `id`. */
function rowOf(panel: HTMLElement, id: string): HTMLElement {
  const row = within(panel).getByText(id).closest("tr");
  if (!row) throw new Error(`no row for ${id}`);
  return row;
}

/** A row's cells after its case, without the header the Table repeats in each for phones. */
const cellsOf = (row: HTMLElement) => [...row.querySelectorAll("td")].slice(1).map((td) => td.lastChild?.textContent);

/** The config pairs the panel prints, in the order it prints them. */
const pairsOf = (panel: HTMLElement) =>
  [...panel.querySelectorAll("dl > div")].map((pair) => [
    pair.querySelector("dt")?.textContent,
    pair.querySelector("dd")?.textContent,
  ]);

/** The badge that draws `text`, by the state Click UI's class names it with. */
function badgeState(panel: HTMLElement, text: string): string {
  const badge = within(panel).getByText(text).closest("[class*='typestate']");
  return /typestate_[a-z]+-([a-z]+)/.exec(badge?.className ?? "")?.[1] ?? "";
}

beforeEach(() => {
  resetNamespaceRoleCache();
  signIn("admin");
  vi.mocked(getSuiteAt).mockResolvedValue(SUITE);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  useStore.setState({ whoami: null, myNamespaces: null });
});

describe("ProposalChecks", () => {
  // Fails if a case that could not run is drawn as a regression or a failure, or turns the
  // headline into a failed one.
  it("an unavailable case is not a regression", async () => {
    show(
      results({
        cases: [
          result("old-refund-window", "pass", "pass", "same", "must_not_state"),
          result("refund-window", "pass", "unavailable", "unavailable"),
        ],
      }),
    );
    const panel = await covered();
    expect(badgeState(panel, "1 could not run")).toBe("warning");
    expect(cellsOf(rowOf(panel, "refund-window"))).toEqual([
      "Expected answer",
      "Passed",
      "Could not run",
      "Could not run",
    ]);
    expect(within(panel).queryByText("Regressed")).toBeNull();
    expect(within(panel).queryByText("Failed")).toBeNull();
    expect(within(panel).queryByText(/\bfailed\b/)).toBeNull();
  });

  // Fails if a satisfied state is drawn as a success: a pass says nothing about the
  // questions the suite does not ask.
  it("a pass draws no success badge", async () => {
    show(
      results({
        state: "satisfied",
        cases: [
          result("old-refund-window", "pass", "pass", "same", "must_not_state"),
          result("refund-window", "fail", "pass", "fixed"),
        ],
      }),
    );
    const panel = await covered();
    expect(badgeState(panel, "2 of 2 passed · revision 5")).toBe("neutral");
    expect(badgeState(panel, "Fixed")).toBe("neutral");
    expect(panel.querySelector("[class*='success']")).toBeNull();
    // The words for two arms that agree.
    expect(cellsOf(rowOf(panel, "old-refund-window")).at(-1)).toBe("Unchangeddoes not tell the two apart");
  });

  // Fails if the kinds the suite has no case of, or what a pass says, show only beside a
  // table: a key with no result set would then read as fully covered.
  it("the coverage lines always render", async () => {
    const { unmount } = show(results());
    let panel = await covered();
    expect(badgeState(panel, "No results yet")).toBe("warning");
    expect(within(panel).queryByRole("table")).toBeNull();
    expect(within(panel).getByText("A runner records results.")).toBeInTheDocument();
    expect(within(panel).getByText("This suite holds no “Should decline” case.")).toBeInTheDocument();
    expect(within(panel).queryByText(/Must not state/)).toBeNull();
    expect(within(panel).getByText(PASS_SAYS)).toBeInTheDocument();
    // No set decides, so no case text is read.
    expect(getSuiteAt).not.toHaveBeenCalled();
    unmount();

    show(
      results({
        state: "satisfied",
        cases: [result("refund-window", "pass", "pass", "same")],
        kinds: { expect: 1, decline: 0, must_not_state: 0 },
      }),
    );
    panel = await covered();
    expect(within(panel).getByRole("table", { name: "Case results" })).toBeInTheDocument();
    expect(within(panel).getByText("This suite holds no “Should decline” case.")).toBeInTheDocument();
    expect(within(panel).getByText("This suite holds no “Must not state” case.")).toBeInTheDocument();
    expect(within(panel).getByText(PASS_SAYS)).toBeInTheDocument();
    expect(within(panel).queryByText("A runner records results.")).toBeNull();
  });

  // Fails if a regressed case is listed below the others, is not marked as the one danger
  // of its row, or does not open to what the case asks and expects.
  it("a regressed case opens its prompt and expectation", async () => {
    show(
      results({
        state: "failed",
        earlier: 2,
        earlier_failed: 1,
        cases: [
          result("a-unchanged", "pass", "pass", "same"),
          result("b-fixed", "fail", "pass", "fixed"),
          result("c-could-not-run", "pass", "unavailable", "unavailable"),
          result("d-failed", "fail", "fail", "same"),
          result("refund-window", "pass", "fail", "regressed"),
        ],
      }),
    );
    const panel = await covered();
    expect(badgeState(panel, "2 failed")).toBe("danger");
    expect(badgeState(panel, "Regressed")).toBe("danger");
    // Regressed, failed, could not run, fixed, unchanged.
    const table = within(panel).getByRole("table", { name: "Case results" });
    expect([...table.querySelectorAll("tbody tr")].map((tr) => cellsOf(tr as HTMLElement).at(-1))).toEqual([
      "Regressed",
      "Unchangeddoes not tell the two apart",
      "Could not run",
      "Fixed",
      "Unchangeddoes not tell the two apart",
    ]);
    expect(within(panel).getByText("2 earlier result sets, 1 failed")).toBeInTheDocument();
    expect(pairsOf(panel)).toEqual([
      ["Model", "model-a"],
      ["Grader", "rubric"],
    ]);

    // The case text is one read, of the revision the results answer for.
    expect(getSuiteAt).toHaveBeenCalledTimes(1);
    expect(vi.mocked(getSuiteAt).mock.calls[0].slice(0, 3)).toEqual([SCOPE, "finance", 5]);
    const row = rowOf(panel, "refund-window");
    expect(within(row).getByText("How long does a customer have to ask for a refund?")).toBeInTheDocument();
    expect(within(row).queryByText("Thirty days from delivery.")).toBeNull();
    const toggle = within(row).getByRole("button", { name: "refund-window" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(within(row).getByText("Thirty days from delivery.")).toBeInTheDocument();
    // The runs a case was written from are the Regression suites page's to show.
    expect(within(row).queryByRole("list", { name: "Origin runs" })).toBeNull();
  });

  // Fails if a must_not_state case opens to nothing: its statement is what it checks.
  it("a case that withdraws a statement opens to that statement", async () => {
    show(
      results({ state: "failed", cases: [result("old-refund-window", "pass", "fail", "regressed", "must_not_state")] }),
    );
    const row = rowOf(await covered(), "old-refund-window");
    await userEvent.click(within(row).getByRole("button", { name: "old-refund-window" }));
    expect(within(row).getByText("The refund window is fourteen days.")).toBeInTheDocument();
  });

  // Fails if the panel asks for results on behalf of a role the server refuses, draws a
  // role line or a case in place of the state the list served, or words that state from
  // the read it did not make.
  it("a role below admin reads the row's state line and sends nothing", async () => {
    for (const role of ["viewer", "writer"] as const) {
      signIn(role);
      // The read would answer another state: only the row's is drawn.
      show(results({ state: "satisfied" }));
      const panel = await screen.findByRole("region", { name: "Suite checks" });
      // Past the turn in which the panel's read would start.
      await act(async () => {
        await new Promise((turn) => setTimeout(turn, 0));
      });
      expect(badgeState(panel, "1 failed")).toBe("danger");
      expect(panel).toHaveTextContent(/^Suite checks1 failedSuite finance, revision 5$/);
      expect(within(panel).queryByRole("table")).toBeNull();
      expect(readSuiteResults).not.toHaveBeenCalled();
      expect(getSuiteAt).not.toHaveBeenCalled();
      expect(await axeViolations(panel)).toEqual([]);
      cleanup();
      resetNamespaceRoleCache();
    }
  });

  // Fails if a server a build behind, which does not serve the read, shows an error or a
  // heading in the review, while the read is out or after it.
  it("draws no panel when the server lacks the read", async () => {
    const { container, refuse } = showWaiting();
    await waitFor(() => expect(readSuiteResults).toHaveBeenCalledTimes(1));
    expect(container.textContent).toBe("");
    expect(screen.queryByRole("heading")).toBeNull();
    await act(async () => refuse(new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" })));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if the heading or a line of the panel's own is drawn before the read answers, if
  // a slow read shows no loader, or if the region that says the answer is mounted with it
  // and so is not announced.
  it("waits with nothing drawn, then a loader, and says the answer where it waited", async () => {
    const { container, answer } = showWaiting();
    expect(container.textContent).toBe("");
    expect(screen.queryByRole("heading")).toBeNull();
    const waiting = screen.getAllByRole("status");
    // The loader holds back 300 ms, so a fast answer never flashes it.
    const loader = await screen.findByText("Loading suite checks");
    expect(loader.closest("[role='status']")).not.toBeNull();
    expect(screen.queryByRole("heading")).toBeNull();

    await act(async () => answer(NOT_COVERED));
    const said = await screen.findByText("No regression suite covers this key.");
    expect(waiting).toContain(said.closest("[role='status']"));
    expect(screen.getByRole("heading", { name: "Suite checks" })).toBeInTheDocument();
    expect(screen.queryByText("Loading suite checks")).toBeNull();
  });

  // Fails if a failed read looks like a key no suite covers, or like a pass.
  it("says its own failure when the read fails", async () => {
    show(new ApiError({ status: 500, message: "boom" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/^Couldn't load the suite checks: /);
    const panel = screen.getByRole("region", { name: "Suite checks" });
    expect(within(panel).queryByText("No regression suite covers this key.")).toBeNull();
    expect(within(panel).queryByRole("table")).toBeNull();
  });

  // Fails if results show without the text of their cases as though it were read.
  it("says its own failure when the case text cannot be read", async () => {
    vi.mocked(getSuiteAt).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    show(results({ state: "satisfied", cases: [result("refund-window", "pass", "pass", "same")] }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Couldn't load the suite checks: /);
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails if a key outside every suite reads as checked, or the panel reads case text for it.
  it("says that no suite covers the key, and links to the suites", async () => {
    show(NOT_COVERED);
    const panel = await screen.findByRole("region", { name: "Suite checks" });
    expect(await within(panel).findByText("No regression suite covers this key.")).toBeInTheDocument();
    expect(within(panel).queryByText(PASS_SAYS)).toBeNull();
    expect(getSuiteAt).not.toHaveBeenCalled();
    await userEvent.click(within(panel).getByRole("button", { name: "Open Regression suites" }));
    expect(window.location.pathname).toBe("/admin/suites");
  });

  // Fails if results recorded for other content or an earlier revision read as this
  // content's, or as none at all.
  it("says when the only results are for other content or an earlier revision", async () => {
    show(results({ state: "outdated" }));
    const panel = await covered();
    expect(badgeState(panel, "Results are for other content or an earlier revision")).toBe("warning");
    expect(within(panel).getByText("A runner records results.")).toBeInTheDocument();
    expect(within(panel).queryByRole("table")).toBeNull();
  });

  // Fails if a suite whose cases drifted reads as outdated results, or asks a runner for
  // results: they cannot clear drift, and the hold text beside Accept repeats the headline.
  it("names the re-pin before outdated results when cases drifted", async () => {
    const answer = results({ state: "outdated", required: true, drifted: 1 });
    show(answer);
    const panel = await covered();
    expect(badgeState(panel, "1 drifted: pin current evidence")).toBe("warning");
    expect(requiredHold(answer)).toBe("1 drifted: pin current evidence");
    expect(within(panel).queryByText(/earlier revision/)).toBeNull();
    expect(within(panel).queryByText("A runner records results.")).toBeNull();
    expect(
      within(panel).getByText(
        "Pin the current evidence of the drifted cases, then a runner records results at the revision that publish writes.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole("button", { name: "Open suite finance" }));
    expect(window.location.pathname).toBe("/admin/suites");
    expect(new URLSearchParams(window.location.search).get("suite")).toBe("finance");
  });

  // Fails if a drifted case's outcome is drawn as a failure or a regression, or ranked as
  // one, while the headline leaves it out of the counts.
  it("a drifted case is marked and never ranks as a failure", async () => {
    show(
      results({
        state: "missing",
        drifted: 1,
        passed: 1,
        failed: 0,
        cases: [
          result("a-could-not-run", "pass", "unavailable", "unavailable"),
          result("old-refund-window", "pass", "pass", "same", "must_not_state"),
          { ...result("refund-window", "pass", "fail", "regressed"), drifted: true },
        ],
      }),
    );
    const panel = await covered();
    expect(badgeState(panel, "1 drifted: pin current evidence")).toBe("warning");
    expect(within(panel).queryByText("Regressed")).toBeNull();
    expect(badgeState(panel, "Drifted")).toBe("warning");
    expect(cellsOf(rowOf(panel, "refund-window"))).toEqual([
      "Expected answer",
      "Passed",
      "Failed",
      "Driftedleft out of the counts",
    ]);
    // Drifted, then could not run, then unchanged.
    const table = within(panel).getByRole("table", { name: "Case results" });
    const first = [...table.querySelectorAll("tbody tr")].map((tr) => tr.querySelector("td")?.lastChild?.textContent);
    expect(first).toEqual(
      [/^refund-window/, /^a-could-not-run/, /^old-refund-window/].map((re) => expect.stringMatching(re)),
    );
  });

  // Fails if the read names another key or hash than the review shows.
  it("reads the results of the key and the hash it was handed", async () => {
    show(NOT_COVERED);
    await waitFor(() => expect(readSuiteResults).toHaveBeenCalledTimes(1));
    expect(vi.mocked(readSuiteResults).mock.calls[0].slice(0, 3)).toEqual([SCOPE, { memoryKey: KEY }, HASH]);
  });

  // Fails if the line prints the model alone, orders the pairs as the runner sent them, or
  // words a key the runner chose as though this build knew it.
  it("prints every pair of the config, the model first, known keys in words and the others in mono", async () => {
    show(
      results({
        state: "satisfied",
        cases: [result("refund-window", "pass", "pass", "same")],
        config: {
          trials: "3 of 3",
          zeta: "z",
          model: "model-a",
          candidate_read: "search",
          grader: "rubric",
          alpha: "a",
        },
      }),
    );
    const panel = await covered();
    expect(pairsOf(panel)).toEqual([
      ["Model", "model-a"],
      ["Grader", "rubric"],
      ["Trials", "3 of 3"],
      ["Candidate read", "search"],
      ["alpha", "a"],
      ["zeta", "z"],
    ]);
    const terms = [...panel.querySelectorAll("dt")];
    expect(terms.map((dt) => dt.className.includes("font-mono"))).toEqual([false, false, false, false, true, true]);
    for (const dd of panel.querySelectorAll("dd")) expect(dd.className).toContain("font-mono");
    expect(within(panel).queryByText(/\bwith\b/)).toBeNull();
    expect(await axeViolations(panel)).toEqual([]);
  });

  // Fails if a set recorded with no config draws an empty list.
  it("a set with an empty config prints no pair", async () => {
    show(results({ state: "satisfied", cases: [result("refund-window", "pass", "pass", "same")], config: {} }));
    const panel = await covered();
    expect(within(panel).getByRole("table", { name: "Case results" })).toBeInTheDocument();
    expect(panel.querySelector("dl")).toBeNull();
  });

  // Fails if a long result set draws every row at once, or Show more drops the order.
  it("draws the first 20 cases and shows the rest on request", async () => {
    const many = Array.from({ length: 23 }, (_, i) =>
      result(`case-${String(i).padStart(2, "0")}`, "pass", i === 22 ? "fail" : "pass", i === 22 ? "regressed" : "same"),
    );
    vi.mocked(getSuiteAt).mockResolvedValue({ ...SUITE, cases: [] });
    show(results({ state: "failed", cases: many }));
    const panel = await covered();
    const rows = () => within(panel).getByRole("table").querySelectorAll("tbody tr");
    expect(rows()).toHaveLength(20);
    // The regressed case leads, though its id sorts last.
    expect(rows()[0]).toHaveTextContent("case-22");
    await userEvent.click(within(panel).getByRole("button", { name: "Show 3 more" }));
    expect(rows()).toHaveLength(23);
    expect(within(panel).queryByRole("button", { name: /^Show \d+ more$/ })).toBeNull();
  });

  // Fails on an unnamed table, a badge or a toggle a screen reader cannot tell apart, or a
  // heading out of order.
  it("has no axe violations with rows, one of them open", async () => {
    show(
      results({
        state: "failed",
        earlier: 1,
        cases: [
          result("old-refund-window", "pass", "pass", "same", "must_not_state"),
          result("refund-window", "pass", "fail", "regressed"),
        ],
      }),
    );
    const panel = await covered();
    await userEvent.click(within(panel).getByRole("button", { name: "refund-window" }));
    expect(await axeViolations(panel)).toEqual([]);
    // The headline is in a live region, so it is announced when the read answers.
    expect(within(panel).getByText("1 failed").closest("[role='status']")).not.toBeNull();
  });
});

describe("HeldSuiteCases", () => {
  const DOC = "docs/policies/refunds.md";
  const CASES = [
    result("old-refund-window", "pass", "pass", "same", "must_not_state"),
    result("refund-window", "pass", "fail", "regressed"),
  ];

  /** Renders the cases of a held document over `answer`, or over the failure the read ends in. */
  function hold(
    answer: SuiteResults | Error,
    target: { memoryKey: string } | { sourceUri: string } = { sourceUri: DOC },
  ) {
    if (answer instanceof Error) vi.mocked(readSuiteResults).mockRejectedValue(answer);
    else vi.mocked(readSuiteResults).mockResolvedValue(answer);
    const refocus = vi.fn();
    const view = render(
      <HeldSuiteCases scope={SCOPE} target={target} contentSha256={HASH} id="held-cases" refocus={refocus} />,
    );
    return { ...view, refocus };
  }

  // Fails if a document's results are asked for under a key, or the cases of a hold are
  // drawn without the table a review draws.
  it("reads a document's results by its address and draws its cases", async () => {
    const { container } = hold(results({ state: "failed", cases: CASES }));
    const table = await screen.findByRole("table", { name: "Case results" });
    expect(vi.mocked(readSuiteResults).mock.calls.map((call) => call.slice(0, 3))).toEqual([
      [SCOPE, { sourceUri: DOC }, HASH],
    ]);
    const panel = container.querySelector("#held-cases") as HTMLElement;
    expect(panel).toContainElement(table);
    expect(badgeState(panel, "1 failed")).toBe("danger");
    expect(within(panel).getByText("1 failed").closest("[role='status']")).not.toBeNull();
    expect(panel).toHaveTextContent("Suite finance, revision 5");
    expect(pairsOf(panel)).toEqual([
      ["Model", "model-a"],
      ["Grader", "rubric"],
    ]);
    // The button that opened the cases names them: the panel has no heading of its own.
    expect(screen.queryByRole("heading")).toBeNull();
    expect(within(panel).getByText(PASS_SAYS)).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a hash with no result set reads as the review's line, which tells the reader
  // who records results and not that this hash has none, or reads case text for it.
  it("says that no results are recorded for the hash", async () => {
    const { container } = hold(results());
    expect(await screen.findByText("No results are recorded for this hash yet.")).toBeInTheDocument();
    const panel = container.querySelector("#held-cases") as HTMLElement;
    expect(badgeState(panel, "No results yet")).toBe("warning");
    expect(within(panel).queryByText("A runner records results.")).toBeNull();
    expect(within(panel).queryByRole("link")).toBeNull();
    expect(within(panel).queryByRole("table")).toBeNull();
    expect(within(panel).getByText("This suite holds no “Should decline” case.")).toBeInTheDocument();
    expect(within(panel).getByText(PASS_SAYS)).toBeInTheDocument();
    expect(getSuiteAt).not.toHaveBeenCalled();
  });

  // Fails if a failed read draws a result, offers no second read, or leaves the focus on a
  // button that Retry removed.
  it("a failed read says so, and Retry reads again", async () => {
    const { refocus } = hold(new ApiError({ status: 500, message: "boom" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/^The results could not be read\. /);
    expect(screen.queryByRole("table")).toBeNull();
    vi.mocked(readSuiteResults).mockResolvedValue(results({ state: "failed", cases: CASES }));
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(refocus).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("table", { name: "Case results" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(readSuiteResults).toHaveBeenCalledTimes(2);
  });

  // Fails if results show without the text of their cases as though it were read.
  it("a failed read of the case text says so", async () => {
    vi.mocked(getSuiteAt).mockRejectedValue(new ApiError({ status: 500, message: "boom" }));
    hold(results({ state: "failed", cases: CASES }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/^The results could not be read\. /);
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails if a server a release behind, which does not serve the read, shows nothing where
  // the person asked for the cases, or shows its refusal as an error of this server.
  it("a server without the read says it is a release behind", async () => {
    hold(new ApiError({ status: 404, code: "NOT_FOUND", message: "no such operation" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      /^This server is a release behind and cannot show the cases yet\. Try again after the upgrade\.Retry$/,
    );
    expect(alert).not.toHaveTextContent("could not be read");
  });

  // Fails if a document outside every suite is called a key, or either reads as checked.
  it("says when no suite covers the document, and the key", async () => {
    const { unmount } = hold(NOT_COVERED);
    const said = await screen.findByText("No regression suite covers this document.");
    expect(said.closest("[role='status']")).not.toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(getSuiteAt).not.toHaveBeenCalled();
    unmount();

    hold(NOT_COVERED, { memoryKey: KEY });
    expect(await screen.findByText("No regression suite covers this key.")).toBeInTheDocument();
    expect(vi.mocked(readSuiteResults).mock.calls.at(-1)?.slice(0, 3)).toEqual([SCOPE, { memoryKey: KEY }, HASH]);
    expect(screen.queryByRole("link")).toBeNull();
  });
});
