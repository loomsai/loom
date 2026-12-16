import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeRepoSummary, ReadingStep, ReviewBriefResponse } from "../../api";
import {
  headNotInMirror,
  NOT_INDEXED,
  notInHistory,
  PR_HISTORY_OFF,
  STORED_ORDER,
  WHY_OPEN_PR,
} from "../../lib/codeWords";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { codeRepoFixture } from "../../test/codeRepos";
import { act, cleanup, render, screen, within } from "../../test/rtl";
import { ReviewBriefDrawer, type BriefTarget } from "./ReviewBriefDrawer";

// One drawer for a PR's review brief: the merged brief, else the open one, else why there is
// none. A repository target is resolved to its trunk code namespace first, and a repository
// that is not indexed, or not readable, makes no call.

const reviewBrief = vi.fn();
const codeCoverage = vi.fn();
const codeWhy = vi.fn();
const sharedCodeRepos = vi.fn();
vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    reviewBrief: (...a: unknown[]) => reviewBrief(...a),
    codeCoverage: (...a: unknown[]) => codeCoverage(...a),
    codeWhy: (...a: unknown[]) => codeWhy(...a),
    listMine: vi.fn(async () => []),
    isAuthDisabled: () => true,
  };
});
vi.mock("../../lib/sharedReads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../lib/sharedReads")>()),
  sharedCodeRepos: (...a: unknown[]) => sharedCodeRepos(...a),
}));

const MERGE = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432";

const step = (n: number, over: Partial<ReadingStep> = {}): ReadingStep => ({
  step: n,
  kind: "symbol",
  qualified_name: `billing.f${n}`,
  path: "billing/models.py",
  start_line: 10 * n,
  end_line: 10 * n + 5,
  role: n === 1 ? "entry" : "callee",
  depth: n - 1,
  called_by: n === 1 ? [] : [`billing.f${n - 1}`],
  decisions: [],
  conventions: [],
  ...over,
});

const brief = (over: Partial<ReviewBriefResponse> = {}): ReviewBriefResponse => ({
  verdict: "ok",
  verdict_causes: [],
  pr_number: 830,
  merge_sha: MERGE,
  source: "precomputed",
  order: "reading",
  sections: { symbols: { rows: [], order: "reading", steps: [step(1), step(2)] } },
  runs: [],
  ignored_args: [],
  ...over,
});

const missing = (over: Partial<ReviewBriefResponse> = {}) =>
  brief({ source: "missing", merge_sha: "", sections: {}, runs: undefined, ...over });

const repo = (over: Partial<CodeRepoSummary>): CodeRepoSummary => ({ ...codeRepoFixture, ...over });

beforeEach(() => {
  for (const f of [reviewBrief, codeCoverage, codeWhy, sharedCodeRepos]) f.mockReset();
  useStore.setState({ identity: { org: "dev", namespace: "team", agent: "loom-ui" } });
});
afterEach(cleanup);

function show(target: BriefTarget, pr = 830) {
  return render(<ReviewBriefDrawer open onOpenChange={() => {}} target={target} prNumber={pr} />);
}

describe("the review brief drawer", () => {
  it("shows a merged PR's steps in reading order, each with Why at the merge commit", async () => {
    reviewBrief.mockResolvedValue(brief());
    codeWhy.mockResolvedValue({ verdict: "unknown", causes: [], prs: [], runs: [], related_decisions: [] });
    show({ namespace: "code-app" });
    const dialog = await screen.findByRole("dialog", { name: "PR #830" });
    expect(await within(dialog).findByText("billing.f2")).toBeInTheDocument();
    expect(within(dialog).getByText("Merged")).toBeInTheDocument();
    expect(within(dialog).getByText("Entry point")).toBeInTheDocument();
    expect(within(dialog).getByText("billing/models.py:20–25")).toBeInTheDocument();
    expect(reviewBrief).toHaveBeenCalledTimes(1);
    expect(reviewBrief.mock.calls[0].slice(0, 3)).toEqual([
      "dev",
      { namespace: "code-app" },
      { prNumber: 830, open: false },
    ]);

    const why = within(dialog).getAllByRole("button", { name: "Why" })[0];
    expect(why).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(why);
    expect(why).toHaveAttribute("aria-expanded", "true");
    expect(codeWhy.mock.calls[0][1]).toMatchObject({ path: "billing/models.py", startLine: 10, atCommit: MERGE });
    expect(await axeViolations(dialog)).toEqual([]);
  });

  it("shows an open PR's brief when no merged one is stored, with no Why", async () => {
    reviewBrief.mockResolvedValueOnce(missing()).mockResolvedValueOnce(brief({ overlay: true, source: "built" }));
    show({ namespace: "code-app" });
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Open")).toBeInTheDocument();
    expect(reviewBrief.mock.calls[1][2]).toEqual({ prNumber: 830, open: true });
    expect(within(dialog).queryByRole("button", { name: "Why" })).toBeNull();
    expect(within(dialog).getAllByText(WHY_OPEN_PR)).toHaveLength(2);
  });

  it("says when the PR's head is not in Loom's copy yet, and reads again on Retry", async () => {
    reviewBrief
      .mockResolvedValueOnce(missing())
      .mockResolvedValueOnce(missing({ overlay_note: "head_not_in_mirror" }))
      .mockResolvedValueOnce(brief());
    show({ namespace: "code-app" });
    expect(await screen.findByText(headNotInMirror(830))).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("billing.f2")).toBeInTheDocument();
  });

  it("says a missing PR is not in the history, and that PR history is off when it is", async () => {
    reviewBrief.mockResolvedValue(missing());
    codeCoverage.mockResolvedValue({ pr_history_enabled: false });
    show({ namespace: "code-app" }, 851);
    expect(await screen.findByText(`${notInHistory(851)} ${PR_HISTORY_OFF}`)).toBeInTheDocument();
  });

  it("says the repository is not indexed when the server has no entry for it", async () => {
    reviewBrief.mockResolvedValueOnce(missing()).mockResolvedValueOnce(missing({ overlay_note: "no_repo_entry" }));
    show({ namespace: "code-app" });
    expect(await screen.findByText(NOT_INDEXED)).toBeInTheDocument();
    expect(codeCoverage).not.toHaveBeenCalled();
  });

  it("lists the stored rows under a note when the server does not order them", async () => {
    reviewBrief.mockResolvedValue(
      brief({
        ignored_args: ["order"],
        sections: { symbols: { rows: [{ qualified_name: "billing.stored", path: "billing/x.py", start_line: 3 }] } },
      }),
    );
    show({ namespace: "code-app" });
    expect(await screen.findByText(STORED_ORDER)).toBeInTheDocument();
    expect(screen.getByText("billing.stored")).toBeInTheDocument();
    expect(screen.getByText("billing/x.py:3")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Why" })).toBeNull();
  });
});

describe("a repository target", () => {
  const trunk = repo({ namespace: "code-app", repo: "acme/app", branch: "main", primary_namespace: "code-app" });
  const release = repo({ namespace: "code-app-25-8", repo: "acme/app", branch: "25.8", primary_namespace: "code-app" });

  it("reads the trunk's code namespace, not a release branch's", async () => {
    sharedCodeRepos.mockResolvedValue([release, trunk]);
    reviewBrief.mockResolvedValue(brief());
    show({ repo: "Acme/App" });
    await screen.findByText("billing.f2");
    expect(reviewBrief.mock.calls[0][1]).toEqual({ namespace: "code-app" });
  });

  it("resolves on a host that keeps no mirror (no default branch)", async () => {
    sharedCodeRepos.mockResolvedValue([{ ...trunk, default_branch: "" }]);
    reviewBrief.mockResolvedValue(brief());
    show({ repo: "acme/app" });
    await screen.findByText("billing.f2");
    expect(reviewBrief.mock.calls[0][1]).toEqual({ namespace: "code-app" });
  });

  it("makes no call when the trunk is unreadable, even with a readable branch", async () => {
    sharedCodeRepos.mockResolvedValue([{ ...trunk, readable: false }, release]);
    show({ repo: "acme/app" });
    expect(await screen.findByText(NOT_INDEXED)).toBeInTheDocument();
    expect(reviewBrief).not.toHaveBeenCalled();
  });

  it("makes no call for a repository with no entry", async () => {
    sharedCodeRepos.mockResolvedValue([trunk]);
    show({ repo: "acme/other" });
    expect(await screen.findByText(NOT_INDEXED)).toBeInTheDocument();
    expect(reviewBrief).not.toHaveBeenCalled();
  });

  it("shows another PR's loader, never the brief before it", async () => {
    sharedCodeRepos.mockResolvedValue([trunk]);
    reviewBrief.mockResolvedValueOnce(brief());
    const { rerender } = render(
      <ReviewBriefDrawer open onOpenChange={() => {}} target={{ repo: "acme/app" }} prNumber={830} />,
    );
    await screen.findByText("billing.f2");
    let answer: (b: ReviewBriefResponse) => void = () => {};
    reviewBrief.mockReturnValueOnce(new Promise((r) => (answer = r)));
    rerender(<ReviewBriefDrawer open onOpenChange={() => {}} target={{ repo: "acme/app" }} prNumber={831} />);
    expect(screen.queryByText("billing.f2")).toBeNull();
    await act(async () => answer(brief({ pr_number: 831, sections: { symbols: { steps: [step(3)] } } })));
    expect(await screen.findByText("billing.f3")).toBeInTheDocument();
  });
});
