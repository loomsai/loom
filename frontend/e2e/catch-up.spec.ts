import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import {
  catchUpPr,
  installCoordination,
  runDetailSeed,
  type CoordinationCalls,
  type CoordinationScenario,
} from "./coordination";
import { codeReposFixture, installApi } from "./fixtures";

// A repository's Catch up tab lists what merged in an area since the reader last caught up,
// by module; any PR opens in one review brief drawer, from the tab, a PR packs row, Go to
// PR or a run, with its steps in reading order and Why under each.

const DAY = 24 * 3600 * 1000;
const at = (daysAgo: number) => new Date(Date.now() - daysAgo * DAY).toISOString();
const MERGE = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432";

/** A run linked to a PR, as the brief and Why list it. */
const linkedRun = (extra: Record<string, unknown> = {}) => ({
  run_id: "cc-linked",
  namespace: "default",
  pr_number: 830,
  client: "claude-code",
  started_by: "human:maya@example.com",
  started_at: at(3),
  outcome: "completed",
  presence_only: false,
  link_source: "trailer",
  goal: "Move the task lease into the domain",
  summary: { done: "Moved the lease check", dropped: [] },
  requirements: [{ id: "R1", text: "A lease never outlives its task", covered: false }],
  checks: [{ name: "pytest", latest: "fail", streak: 1 }],
  decisions: [],
  ...extra,
});

const step = (n: number, name: string, role: string, calledBy: string[]) => ({
  step: n,
  kind: "symbol",
  qualified_name: name,
  path: "server/tasks/domain/lease.py",
  start_line: 10 * n,
  end_line: 10 * n + 8,
  role,
  depth: n - 1,
  called_by: calledBy,
  decisions: [],
  conventions: [],
});

const mergedBrief = {
  verdict: "ok",
  verdict_causes: [],
  pr_number: 830,
  merge_sha: MERGE,
  source: "precomputed",
  order: "reading",
  sections: {
    symbols: {
      order: "reading",
      steps: [
        step(1, "tasks.app.renew", "entry", []),
        step(2, "tasks.domain.lease_ok", "callee", ["tasks.app.renew"]),
        step(3, "tasks.domain.expires_at", "callee", ["tasks.domain.lease_ok"]),
      ],
    },
  },
  runs: [linkedRun()],
};

function scenario(over: CoordinationScenario = {}): CoordinationScenario {
  return {
    catchUp: {
      prs: [
        catchUpPr(830, "server/tasks/domain/", at(5), { title: "Move the lease check", runs: [linkedRun()] }),
        catchUpPr(831, "server/tasks/app/", at(4), { title: "Renew on heartbeat" }),
        catchUpPr(832, "server/tasks/domain/", at(2), { title: "Expire leases at the deadline" }),
      ],
    },
    briefs: {
      830: { merged: mergedBrief },
      851: { open: { ...mergedBrief, pr_number: 851, merge_sha: "", source: "built", overlay: true } },
    },
    why: { verdict: "found", prs: [], runs: [linkedRun()], related_decisions: [] },
    ...over,
  };
}

// The ClickHouse fixture's branches, and acme/api, which the seeded runs are of.
function repos() {
  const rows = codeReposFixture();
  return [
    ...rows,
    { ...rows[0], namespace: "code-acme-api", repo: "acme/api", branch: "main", primary_namespace: "code-acme-api" },
  ];
}

async function open(page: Page, query: string, over: CoordinationScenario = {}): Promise<CoordinationCalls> {
  await installApi(page, { codeRepos: repos() });
  const calls = await installCoordination(page, scenario(over));
  await page.goto(`/repositories?repo=code-clickhouse&tab=catch-up${query}`);
  return calls;
}

const remembered = (calls: CoordinationCalls) => (calls["code.catch_up"] ?? []).filter((b) => b.remember === true);

test("lists the area's PRs by module, walks one in reading order, and says why its lines exist", async ({ page }) => {
  const calls = await open(page, "&scope=prefix:server/tasks/");
  const tab = page.getByRole("tabpanel", { name: "Catch up" });
  await expect(tab.getByRole("heading", { name: /server\/tasks\/domain\// })).toBeVisible();
  await expect(tab.getByRole("heading", { name: /server\/tasks\/app\// })).toBeVisible();
  await expect(tab.getByRole("button", { name: /^#8\d\d / })).toHaveCount(3);
  await expect(tab.getByText(/^Since .+, the last 30 days \(no catch-up of yours is still saved here\)/)).toBeVisible();
  expect(await violations(page)).toEqual([]);

  await tab.getByRole("button", { name: "#830 Move the lease check" }).click();
  const drawer = page.getByRole("dialog", { name: "PR #830 · Move the lease check" });
  await expect(drawer.getByText("Merged")).toBeVisible();
  // Each step's name, in the order the walk reads them: the entry, then what it calls.
  await expect(drawer.locator("ol > li span.font-mono.break-all")).toHaveText([
    "tasks.app.renew",
    "tasks.domain.lease_ok",
    "tasks.domain.expires_at",
  ]);
  expect(await violations(page)).toEqual([]);

  const why = drawer.getByRole("button", { name: "Why" }).first();
  await why.click();
  const panel = drawer.locator(`[id="${await why.getAttribute("aria-controls")}"]`);
  await expect(panel.getByText("Move the task lease into the domain")).toBeVisible();
  expect(calls["code.why"]?.[0]).toMatchObject({ start_line: 10, end_line: 18, at_commit: MERGE });
  expect(await violations(page)).toEqual([]);
  expect(remembered(calls)).toEqual([]);
});

test("keeps the list across a reload until Mark as caught up moves the position", async ({ page }) => {
  const calls = await open(page, "&scope=prefix:server/tasks/");
  const tab = page.getByRole("tabpanel", { name: "Catch up" });
  await expect(tab.getByRole("button", { name: /^#8\d\d / })).toHaveCount(3);
  await page.reload();
  await expect(tab.getByRole("button", { name: /^#8\d\d / })).toHaveCount(3);
  expect(remembered(calls)).toEqual([]);

  await tab.getByRole("button", { name: "Mark as caught up" }).click();
  await expect(page.getByText("Marked as caught up to PR #832")).toBeVisible();
  expect(remembered(calls)).toHaveLength(1);
  await page.reload();
  await expect(tab.getByText(/^Nothing merged here since /)).toBeVisible();
  await expect(tab.getByText(/^Since .+ \(your last catch-up\), folder server\/tasks\//)).toBeVisible();
});

test("shows the oldest page of a long list and the next without remembering", async ({ page }) => {
  const calls = await open(page, "&scope=prefix:server/tasks/", {
    catchUp: {
      prs: [
        catchUpPr(830, "server/tasks/domain/", at(5)),
        catchUpPr(831, "server/tasks/app/", at(4)),
        catchUpPr(832, "server/tasks/domain/", at(2)),
      ],
      page: 2,
    },
  });
  const tab = page.getByRole("tabpanel", { name: "Catch up" });
  await expect(
    tab.getByText("Showing the oldest 2 PRs. Mark as caught up to continue after PR #831, or"),
  ).toBeVisible();
  await tab.getByRole("button", { name: "show the next 200" }).click();
  await expect(tab.getByRole("button", { name: "#832 Change 832" })).toBeVisible();
  expect(remembered(calls)).toEqual([]);
});

test("says when PR history is off", async ({ page }) => {
  await open(page, "&scope=prefix:server/tasks/", { prHistoryEnabled: false });
  await expect(
    page.getByText("PR history is off on this deployment: an operator sets LOOM_CODE_PR_HISTORY_ENABLED=true."),
  ).toBeVisible();
});

test("Go to PR shows an open PR's run, and says when a PR is not in the history", async ({ page }) => {
  await open(page, "");
  await page.getByRole("button", { name: "Go to PR" }).click();
  const ask = page.getByRole("dialog", { name: "Show a pull request's brief" });
  await ask.getByLabel("PR number").fill("851");
  await ask.getByRole("button", { name: "Show brief" }).click();
  const drawer = page.getByRole("dialog", { name: "PR #851" });
  await expect(drawer.getByText("Open", { exact: true })).toBeVisible();
  await expect(drawer.getByText(/pytest/)).toBeVisible();
  await expect(drawer.getByText("no passing check")).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Why" })).toHaveCount(0);
  await drawer.getByRole("button", { name: "Close" }).click();

  await page.goto("/repositories?repo=code-clickhouse&pr=999");
  await expect(page.getByText("PR #999 is not in this repository's PR history.")).toBeVisible();
});

test("a PR packs row and a run's PR open the same drawer", async ({ page }) => {
  await installApi(page, { codeRepos: repos() });
  await installCoordination(page, {
    ...scenario({ briefs: { 812: { merged: { ...mergedBrief, pr_number: 812 } }, 830: { merged: mergedBrief } } }),
    runDetails: { "cc-detail": runDetailSeed(Date.now()) },
  });
  await page.route("**/v1/code.context_packs", (route) =>
    route.fulfill({
      json: {
        rows: [
          {
            pr_number: 830,
            merge_commit_sha: MERGE,
            pack_tokens: 1200,
            created_at: at(5),
            title: "Move the lease check",
            author: "maya",
            merged_at: at(5),
          },
        ],
        total: 1,
      },
    }),
  );
  await page.goto("/repositories?repo=code-clickhouse&tab=packs");
  await page.getByRole("button", { name: "Open review brief" }).click();
  await expect(page.getByRole("dialog", { name: "PR #830 · Move the lease check" }).getByText("Merged")).toBeVisible();

  await page.goto("/runs?run=cc-detail");
  const run = page.getByRole("dialog", { name: "Rename Invoice.total to amount" });
  await run.getByRole("button", { name: "PR #812", exact: true }).click();
  const drawer = page.getByRole("dialog", { name: "PR #812" });
  await expect(drawer.getByText("Merged")).toBeVisible();
  expect(new URL(page.url()).searchParams.get("pr_repo")).toBe("acme/api");
  expect(await violations(page)).toEqual([]);
});

test("names no hidden run, and says whom to ask for a run a maintainer sees the presence of", async ({ page }) => {
  await open(page, "&pr=830", { briefs: { 830: { merged: { ...mergedBrief, runs: [] } } } });
  await expect(page.getByRole("dialog", { name: "PR #830" }).getByText("No run you can read is linked.")).toBeVisible();

  await installCoordination(page, {
    briefs: {
      830: {
        merged: {
          ...mergedBrief,
          runs: [{ ...linkedRun(), namespace: "other-team", presence_only: true, goal: undefined, summary: undefined }],
        },
      },
    },
  });
  await page.reload();
  const drawer = page.getByRole("dialog", { name: "PR #830" });
  await expect(drawer.getByText(/^Details hidden: ask /)).toBeVisible();
  await expect(drawer.getByText("Move the task lease into the domain")).toHaveCount(0);
});
