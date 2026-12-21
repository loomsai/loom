import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSuiteAt, readSuiteResults, type SuiteResults } from "../api/suiteResults";
import type { SuiteDetail } from "../api/suites";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { type SuiteHold, SuiteHoldNotice, suiteHold } from "./SuiteHoldNotice";

// What a write refused by a required regression suite shows in place: the key, the suite,
// its state, the hash results are recorded under and who acts next; and the cases of the
// held text, which an administrator opens under it.

vi.mock("../api/suiteResults", () => ({ readSuiteResults: vi.fn(), getSuiteAt: vi.fn() }));

/** Where the held key lives: the namespace the pages show. */
const SCOPE = { org: "acme", namespace: "team" };

const SHA = "9f".repeat(32);
const MESSAGE = `'glossary/arr' is held by required regression suite 'finance-terms' (revision 4, failed).`;

const entry = {
  memory_key: "glossary/arr",
  suite: "finance-terms",
  revision: 4,
  state: "failed",
  passed: 5,
  failed: 2,
  unavailable: 0,
  content_sha256: SHA,
};

const refusal = (detail: Record<string, unknown>, code = "CHECKS_REQUIRED") =>
  new ApiError({ status: 409, code, message: MESSAGE, detail });

const HOLD: SuiteHold = {
  memoryKey: "glossary/arr",
  sourceUri: "",
  suite: "finance-terms",
  revision: 4,
  state: "failed",
  // A refusal from a server a release behind serves no `drifted`: no case drifted.
  counts: { passed: 5, failed: 2, unavailable: 0, drifted: 0 },
  contentSha256: SHA,
  total: 1,
  message: MESSAGE,
};

/** The results of the held text: two cases, one of them regressed. */
const RESULTS: SuiteResults = {
  covered: true,
  suite: "finance-terms",
  revision: 4,
  required: true,
  state: "failed",
  passed: 1,
  failed: 1,
  unavailable: 0,
  runner: "process:sa:eval-job",
  config: { model: "model-a" },
  recorded_at: "2026-03-04T10:00:00.000Z",
  earlier: 0,
  earlier_failed: 0,
  cases: [
    { case_id: "arr-definition", kind: "expect", baseline: "pass", candidate: "pass", change: "same" },
    { case_id: "arr-window", kind: "expect", baseline: "pass", candidate: "fail", change: "regressed" },
  ],
  kinds: { expect: 2, decline: 0, must_not_state: 0 },
};
const NO_SET: SuiteResults = { ...RESULTS, state: "missing", passed: 0, failed: 0, runner: "", config: {}, cases: [] };

const SUITE: SuiteDetail = {
  found: true,
  revision: 4,
  memory_keys: ["glossary/arr"],
  memory_key_prefixes: [],
  cases: [],
  written_by: "human:olga",
  written_at: "2026-03-04T10:00:00.000Z",
};

const casesButton = (of = "finance-terms") => screen.getByRole("button", { name: `Show the cases of ${of}` });

beforeEach(() => {
  window.history.replaceState(null, "", "/memories");
  useStore.setState({ identity: { ...SCOPE, agent: "loom-ui" }, view: "memories" });
  vi.mocked(readSuiteResults).mockResolvedValue(RESULTS);
  vi.mocked(getSuiteAt).mockResolvedValue(SUITE);
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("suiteHold", () => {
  it("reads the first held entry and the total from the refusal", () => {
    const second = { ...entry, memory_key: "glossary/mrr" };
    expect(suiteHold(refusal({ held: [entry, second], held_total: 7 }))).toEqual({ ...HOLD, total: 7 });
    // A refusal that counts nothing holds the one key it lists.
    expect(suiteHold(refusal({ held: [entry] }))).toEqual(HOLD);
    // A narrowed token is served no state and no counts.
    const { passed: _p, failed: _f, unavailable: _u, ...narrowed } = { ...entry, state: "" };
    expect(suiteHold(refusal({ held: [narrowed], held_total: 1 }))).toEqual({ ...HOLD, state: "", counts: null });
    // The cases left out because their pinned evidence changed.
    const drifted = { ...entry, state: "missing", failed: 0, drifted: 2 };
    expect(suiteHold(refusal({ held: [drifted] }))?.counts).toEqual({
      passed: 5,
      failed: 0,
      unavailable: 0,
      drifted: 2,
    });
  });

  it("answers null for another error and for a refusal with no held list", () => {
    expect(suiteHold(new Error("network down"))).toBeNull();
    expect(suiteHold(refusal({ held: [entry] }, "LOCKED"))).toBeNull();
    for (const held of [undefined, [], "glossary/arr", ["glossary/arr"], [null], [{ suite: "finance-terms" }]])
      expect(suiteHold(refusal({ held, held_total: 1 }))).toBeNull();
  });
});

describe("SuiteHoldNotice", () => {
  it("a writer sees no link to the suite", async () => {
    const { container } = render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("Held by a required regression suite");
    expect(notice).toHaveTextContent("glossary/arr");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent("2 failed");
    expect(notice).toHaveTextContent(`Content hash${SHA}`);
    expect(screen.getByRole("button", { name: "Copy hash" })).toBeInTheDocument();
    expect(notice).toHaveTextContent(
      "An administrator of the namespace records passing results for this hash. Then save again.",
    );
    expect(notice).not.toHaveTextContent("more key");
    expect(screen.queryByRole("link")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("an administrator's link opens the suite's page", async () => {
    const { container } = render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="restore" />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Record passing results for this hash from a runner, then restore again.",
    );
    expect(await axeViolations(container)).toEqual([]);
    expect(screen.getByRole("link", { name: /How a runner records results/ }).getAttribute("href")).toContain(
      "record-results-from-a-runner",
    );
    const link = screen.getByRole("link", { name: "Open suite finance-terms" });
    expect(link.getAttribute("href")).toContain("suite=finance-terms");
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("admin:suites");
    expect(new URLSearchParams(window.location.search).get("suite")).toBe("finance-terms");
  });

  // Fails if a hold with drifted cases asks only for results: a submit cannot clear drift,
  // so the resent write would be held again.
  it("a hold with drifted cases names the re-pin before the results", () => {
    const drifted = { ...HOLD, state: "missing", counts: { passed: 6, failed: 0, unavailable: 0, drifted: 1 } };
    const view = render(<SuiteHoldNotice scope={SCOPE} hold={drifted} admin retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent("1 drifted: pin current evidence");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Pin the current evidence on the suite's page first: that publish writes a new revision. " +
        "Record passing results for this hash at the new revision from a runner, then save again.",
    );
    view.rerender(<SuiteHoldNotice scope={SCOPE} hold={drifted} admin={false} retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "An administrator of the namespace pins the suite's current evidence, then records passing results " +
        "for this hash at the new revision. Then save again.",
    );
  });

  it("a narrowed token's notice shows no state", () => {
    render(<SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, state: "", counts: null }} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("glossary/arr");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent(SHA);
    for (const words of ["failed", "No results yet", "could not run", "Results outdated"])
      expect(notice).not.toHaveTextContent(words);
  });

  it("with no hash served the notice shows the server's sentence and no copy control", () => {
    render(<SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, contentSha256: "" }} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent(MESSAGE);
    expect(notice).not.toHaveTextContent("Content hash");
    expect(screen.queryByRole("button", { name: "Copy hash" })).toBeNull();
  });

  it("names how many more keys are held", () => {
    const view = render(<SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, total: 3 }} admin={false} retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent("2 more keys are held");
    view.rerender(<SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, total: 2 }} admin={false} retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent("1 more key is held");
  });

  it("a document's refusal shows the address and says results are recorded under it", async () => {
    const { memory_key: _key, ...rest } = entry;
    const document = { source_uri: "docs/policies/refunds.md", ...rest };
    const hold = suiteHold(refusal({ held: [document, { ...document, source_uri: "docs/tax.md" }], held_total: 3 }));
    expect(hold).toEqual({ ...HOLD, memoryKey: "", sourceUri: "docs/policies/refunds.md", total: 3 });
    const { container, rerender } = render(<SuiteHoldNotice scope={SCOPE} hold={hold!} admin retry="add" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("docs/policies/refunds.md");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent("2 failed");
    expect(notice).toHaveTextContent(`Content hash${SHA}`);
    expect(screen.getByRole("button", { name: "Copy hash" })).toBeInTheDocument();
    expect(notice).toHaveTextContent("2 more documents are held");
    expect(notice).not.toHaveTextContent("more key");
    expect(notice).toHaveTextContent(
      "Record passing results for this hash from a runner, under the document's address, then add again.",
    );
    expect(screen.getByRole("link", { name: "Open suite finance-terms" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    // Another role reads who records them, and gets no link.
    rerender(<SuiteHoldNotice scope={SCOPE} hold={{ ...hold!, total: 2 }} admin={false} retry="add" />);
    expect(screen.getByRole("alert")).toHaveTextContent("1 more document is held");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "An administrator of the namespace records passing results for this hash. Then add again.",
    );
    expect(screen.queryByRole("link")).toBeNull();
  });

  // Fails if the notice reads the results by itself: a form that meets a hold would then
  // send a read nobody asked for.
  it("nothing is read until an administrator opens the cases", async () => {
    render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="save" />);
    const button = casesButton();
    expect(button).toHaveTextContent("Show the cases");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(button).not.toHaveAttribute("aria-controls");
    // Past the turn in which a read would start.
    await act(async () => {
      await new Promise((turn) => setTimeout(turn, 0));
    });
    expect(readSuiteResults).not.toHaveBeenCalled();
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails if the cases are read for another key or hash than the refusal named, or the
  // table is drawn inside the alert, which is then read out again with every row.
  it("the cases open under the notice, outside the alert", async () => {
    const { container } = render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="save" />);
    await userEvent.click(casesButton());
    const table = await screen.findByRole("table", { name: "Case results" });
    expect(vi.mocked(readSuiteResults).mock.calls.map((call) => call.slice(0, 3))).toEqual([
      [SCOPE, { memoryKey: "glossary/arr" }, SHA],
    ]);
    expect(screen.getByRole("alert")).not.toContainElement(table);
    // The regressed case leads.
    expect(
      [...table.querySelectorAll("tbody tr")].map((tr) => within(tr as HTMLElement).getByText(/^arr-/).textContent),
    ).toEqual(["arr-window", "arr-definition"]);
    const button = casesButton();
    expect(button).toHaveTextContent("Show the cases");
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(document.getElementById(button.getAttribute("aria-controls") ?? "")).toContainElement(table);
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a held document's cases are asked for under a key.
  it("a document's hold reads by its address", async () => {
    const hold = { ...HOLD, memoryKey: "", sourceUri: "docs/policies/refunds.md" };
    render(<SuiteHoldNotice scope={SCOPE} hold={hold} admin retry="add" />);
    await userEvent.click(casesButton());
    await screen.findByRole("table", { name: "Case results" });
    expect(vi.mocked(readSuiteResults).mock.calls.map((call) => call.slice(0, 3))).toEqual([
      [SCOPE, { sourceUri: "docs/policies/refunds.md" }, SHA],
    ]);
  });

  // Fails if a slow read shows nothing, a hash with no result set reads as an error, or
  // Retry leaves the focus on a button that is gone.
  it("the three states under a notice", async () => {
    let answer: (results: SuiteResults) => void = () => {};
    vi.mocked(readSuiteResults).mockReturnValueOnce(new Promise<SuiteResults>((resolve) => (answer = resolve)));
    render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="save" />);
    await userEvent.click(casesButton());
    expect(await screen.findByText("Loading suite checks")).toBeInTheDocument();
    await act(async () => answer(NO_SET));
    expect(await screen.findByText("No results are recorded for this hash yet.")).toBeInTheDocument();
    expect(screen.queryByText("Loading suite checks")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();

    // Closed and opened again over a read that fails.
    vi.mocked(readSuiteResults).mockRejectedValueOnce(new ApiError({ status: 500, message: "boom" }));
    await userEvent.click(casesButton());
    await userEvent.click(casesButton());
    const failed = await screen.findByText(/^The results could not be read\. /);
    expect(failed.closest("[role='alert']")).not.toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(casesButton()).toHaveFocus();
    expect(await screen.findByRole("table", { name: "Case results" })).toBeInTheDocument();
    expect(screen.queryByText(/could not be read/)).toBeNull();
  });

  // Fails if closed cases stay mounted, or opening them again shows what an earlier read
  // answered: results recorded meanwhile would not show.
  it("closing the cases and opening them again reads again", async () => {
    render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="save" />);
    await userEvent.click(casesButton());
    await screen.findByRole("table", { name: "Case results" });
    await userEvent.click(casesButton());
    expect(casesButton()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).toBeNull();
    expect(readSuiteResults).toHaveBeenCalledTimes(1);
    await userEvent.click(casesButton());
    await screen.findByRole("table", { name: "Case results" });
    expect(readSuiteResults).toHaveBeenCalledTimes(2);
  });

  // Fails if a second refusal, for other text, opens on the cases of the first.
  it("a hold of other text starts closed", async () => {
    const view = render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin retry="save" />);
    await userEvent.click(casesButton());
    await screen.findByRole("table", { name: "Case results" });
    view.rerender(
      <SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, contentSha256: "7c".repeat(32) }} admin retry="save" />,
    );
    expect(casesButton()).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("table")).toBeNull();
  });

  // Fails if the cases are offered where the server would refuse the read, where there is
  // no hash to read them for, or where no page shows the namespace.
  it("a reader below administrator, a hold with no hash and a hold in a namespace no page shows have no button", () => {
    const view = render(<SuiteHoldNotice scope={SCOPE} hold={HOLD} admin={false} retry="save" />);
    expect(screen.queryByRole("button", { name: /^Show the cases/ })).toBeNull();
    view.rerender(<SuiteHoldNotice scope={SCOPE} hold={{ ...HOLD, contentSha256: "" }} admin retry="save" />);
    expect(screen.queryByRole("button", { name: /^Show the cases/ })).toBeNull();
    // The link stays: the suite's page opens without a hash.
    expect(screen.getByRole("link", { name: "Open suite finance-terms" })).toBeInTheDocument();
    view.rerender(<SuiteHoldNotice scope={{ org: "acme", namespace: "other" }} hold={HOLD} admin retry="save" />);
    expect(screen.queryByRole("button", { name: /^Show the cases/ })).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "An administrator of the namespace records passing results for this hash. Then save again.",
    );
  });

  // Fails if a document held in a shared collection offers no way to its suite, or the link
  // opens the picked namespace's suites, which do not hold it.
  it("a hold in a shared collection links to the collection's suites", async () => {
    const hold = { ...HOLD, memoryKey: "", sourceUri: "docs/policies/refunds.md" };
    const scope = { org: "acme", namespace: "col-handbook" };
    const view = render(<SuiteHoldNotice scope={scope} hold={hold} admin retry="add" />);
    expect(casesButton()).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "Open suite finance-terms" });
    const href = new URL(link.getAttribute("href") ?? "", window.location.origin);
    expect(href.pathname).toBe("/admin/suites");
    expect(href.searchParams.get("suites_of")).toBe("col-handbook");
    expect(href.searchParams.get("suite")).toBe("finance-terms");
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("admin:suites");
    const address = new URLSearchParams(window.location.search);
    expect(address.get("suites_of")).toBe("col-handbook");
    expect(address.get("suite")).toBe("finance-terms");
    // The cases are read in the collection.
    await userEvent.click(casesButton());
    await waitFor(() => expect(readSuiteResults).toHaveBeenCalledTimes(1));
    expect(vi.mocked(readSuiteResults).mock.calls[0].slice(0, 3)).toEqual([
      scope,
      { sourceUri: "docs/policies/refunds.md" },
      SHA,
    ]);

    // A person's own collection holds no suite, and another memory namespace has no page.
    for (const namespace of ["col-me-ann", "other"]) {
      view.rerender(<SuiteHoldNotice scope={{ org: "acme", namespace }} hold={hold} admin retry="add" />);
      expect(screen.queryByRole("link")).toBeNull();
      expect(screen.queryByRole("button", { name: /^Show the cases/ })).toBeNull();
    }
  });
});
