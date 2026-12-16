import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeWhyResponse, LinkedRun, ReadingStep } from "../../api";
import { WHY_CAUSE_WORDS, WHY_FALLBACK, WHY_NEEDS_NEWER } from "../../lib/codeWords";
import { ApiError } from "../../lib/errors";
import { NO_READABLE_RUN } from "../../lib/runWords";
import { axeViolations } from "../../test/axe";
import { cleanup, render, screen } from "../../test/rtl";
import { WhyPanel } from "./WhyPanel";

// Why a step's lines exist: the PRs that last changed them, the runs behind those PRs and
// the decisions on the file, read at the brief's merge commit.

const codeWhy = vi.fn();
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    codeWhy: (...a: unknown[]) => codeWhy(...a),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => true,
  };
});

beforeEach(() => codeWhy.mockReset());
afterEach(cleanup);

const ID = { org: "dev", namespace: "code-app" };
const MERGE = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432";

const step = (over: Partial<ReadingStep> = {}): ReadingStep => ({
  step: 1,
  kind: "symbol",
  qualified_name: "billing.Invoice.total",
  path: "billing/models.py",
  start_line: 40,
  end_line: 60,
  role: "entry",
  depth: 0,
  called_by: [],
  decisions: [],
  conventions: [],
  ...over,
});

const run: LinkedRun = {
  run_id: "cc-1",
  namespace: "team",
  client: "claude-code",
  started_by: "human:maya",
  started_at: "2026-09-21T11:00:00Z",
  outcome: "completed",
  presence_only: false,
  link_source: "trailer",
  goal: "Rename the invoice total",
};

const why = (over: Partial<CodeWhyResponse> = {}): CodeWhyResponse => ({
  verdict: "found",
  causes: [],
  prs: [
    {
      pr_number: 830,
      title: "Rename total",
      author: "maya",
      merged_at: "2026-09-21T12:00:00Z",
      url: "",
      lines_blamed: 12,
      merge_sha: MERGE,
    },
  ],
  runs: [run],
  related_decisions: [
    {
      memory_key: "constraint/cents",
      namespace: "team",
      kind: "constraint",
      line: "Totals keep their cents",
      via: "path",
      run_id: "",
    },
  ],
  mapped: {},
  ...over,
});

describe("WhyPanel", () => {
  it("reads the step's lines at the merge commit and shows the PR, its run and the decisions", async () => {
    codeWhy.mockResolvedValue(why());
    const { container } = render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    expect(await screen.findByText("Rename the invoice total")).toBeInTheDocument();
    expect(codeWhy).toHaveBeenCalledWith(
      ID,
      { path: "billing/models.py", startLine: 40, endLine: 60, atCommit: MERGE },
      expect.any(AbortSignal),
    );
    expect(screen.getByText("Rename total")).toBeInTheDocument();
    expect(screen.getByText("12 lines")).toBeInTheDocument();
    expect(screen.getByText("Constraint")).toBeInTheDocument();
    expect(screen.getByText("Totals keep their cents")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("asks about the first line alone when the step's end is not known", async () => {
    codeWhy.mockResolvedValue(why());
    render(<WhyPanel id={ID} step={step({ end_line: 0 })} atCommit={MERGE} />);
    await screen.findByText("Rename total");
    expect(codeWhy.mock.calls[0][1]).toMatchObject({ startLine: 40, endLine: 40 });
  });

  it("says no readable run is linked", async () => {
    codeWhy.mockResolvedValue(why({ verdict: "no_readable_run", runs: [] }));
    const { container } = render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    await screen.findByText("Rename total");
    expect(container).toHaveTextContent(NO_READABLE_RUN);
  });

  it.each(Object.entries(WHY_CAUSE_WORDS))("says the %s cause in words", async (cause, words) => {
    codeWhy.mockResolvedValue(why({ verdict: "unknown", causes: [cause], prs: [], runs: [], related_decisions: [] }));
    render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    expect(await screen.findByText(words)).toBeInTheDocument();
    expect(screen.queryByText(WHY_FALLBACK)).toBeNull();
  });

  it("says the fallback for a cause it has no words for, never an empty panel", async () => {
    codeWhy.mockResolvedValue(
      why({ verdict: "unknown", causes: ["blame_failed"], prs: [], runs: [], related_decisions: [] }),
    );
    render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    expect(await screen.findByText(WHY_FALLBACK)).toBeInTheDocument();
  });

  it("says where the head moved the lines", async () => {
    codeWhy.mockResolvedValue(why({ mapped: { start_line: 44, end_line: 64 } }));
    render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    expect(await screen.findByText("Lines 44–64 at the indexed commit")).toBeInTheDocument();
  });

  it("says a server without code.why needs an upgrade, and offers Retry on a failure", async () => {
    codeWhy.mockRejectedValueOnce(new ApiError({ status: 404, code: "", message: "Not Found" }));
    const { unmount } = render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    expect(await screen.findByText(WHY_NEEDS_NEWER)).toBeInTheDocument();
    unmount();

    codeWhy.mockRejectedValueOnce(new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "down" }));
    codeWhy.mockResolvedValueOnce(why());
    render(<WhyPanel id={ID} step={step()} atCommit={MERGE} />);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Rename the invoice total")).toBeInTheDocument();
  });
});
