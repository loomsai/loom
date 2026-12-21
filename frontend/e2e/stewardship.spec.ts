import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The Review queue's Stewardship tab: who answers for each shared memory, in a Click UI
// Table (a list of cards under 769 px), with the namespace's counts, the fallback steward,
// the item dialog a row's key opens and the review a row's menu opens. At desktop and phone
// width it has rows, stays clean under axe and never scrolls the page sideways.

const LIST = {
  items: [
    {
      target_kind: "memory",
      target_key: "glossary/service-level-agreement-for-enterprise-support-with-a-long-key-that-must-wrap",
      agent: "-",
      steward: "",
      responsible: "lead@example.com",
      review_every_days: 90,
      state: "never_reviewed",
      problem: "unassigned",
    },
    {
      target_kind: "memory",
      target_key: "on-call-rota",
      agent: "support",
      steward: "group:ops",
      responsible: "lead@example.com",
      review_every_days: 30,
      state: "never_reviewed",
      problem: null,
    },
    {
      target_kind: "memory",
      target_key: "old-runbook",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 365,
      state: "missing",
      problem: "steward_no_grant",
    },
    {
      target_kind: "memory",
      target_key: "refund-window",
      agent: "-",
      steward: "ana@example.com",
      responsible: "ana@example.com",
      review_every_days: 180,
      state: "never_reviewed",
      problem: null,
    },
  ],
  truncated: false,
  counts: {
    total: 4,
    by_state: { never_reviewed: 3, missing: 1 },
    by_problem: { unassigned: 1, steward_no_grant: 1 },
  },
  fallback_steward: "lead@example.com",
  fallback_problem: null,
};

const READ = {
  found: true,
  item: {
    ...LIST.items[3],
    assigned_by: "lead@example.com",
    assigned_at: new Date(Date.now() - 3 * 24 * 60 * 60_000).toISOString(),
  },
  reviews: [],
};

const SHA = "c".repeat(64);
const MEMORY = {
  found: true,
  org: "dev",
  namespace: "bench",
  agent: "-",
  user_id: "-",
  session_id: "-",
  memory_key: "refund-window",
  value: "Refunds are accepted for 30 days after delivery.",
  content_sha256: SHA,
  version: 4,
  verification: "none",
  status: "active",
  created_at: new Date(Date.now() - 9 * 24 * 60 * 60_000).toISOString(),
  updated_at: new Date(Date.now() - 9 * 24 * 60 * 60_000).toISOString(),
};

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

for (const width of [1400, 375]) {
  test(`the Stewardship tab lists who answers for what at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    let reads = 0;
    await page.route("**/v1/stewardship.list", (route) => {
      reads += 1;
      return route.fulfill({ json: LIST });
    });
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.goto("/admin/review_queue");
    await expect(page.locator("main h1").first()).toBeVisible();
    // Stewardship is in the Browse group.
    await page.getByRole("button", { name: "Browse", exact: true }).click();
    const tab = page.getByRole("tab", { name: "Stewardship", exact: true });
    await expect(tab).toBeVisible();
    // The register is read when the tab opens, not with the page.
    expect(reads).toBe(0);
    await tab.click();
    const table = page.getByRole("table", { name: "Stewardship", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);
    expect(reads).toBe(1);
    await expect(page.getByText(/^In this namespace: 4 items under stewardship/)).toBeVisible();
    await expect(page.getByText("Fallback steward: lead@example.com", { exact: true })).toBeVisible();
    await expect(table.getByText("No steward", { exact: true })).toBeVisible();
    await expect(table.getByText("Steward has no writer grant", { exact: true })).toBeVisible();
    await expect(table.getByText("Item unavailable", { exact: true })).toBeVisible();
    await expect(table.getByText("group ops", { exact: true })).toBeVisible();
    await expect(table.getByText("falls to lead@example.com", { exact: true })).toHaveCount(2);
    await expect(page.getByRole("button", { name: "Mine", exact: true })).toHaveAttribute("aria-pressed", "false");
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // A row's key opens the item: its steward, its interval and who assigned it.
    await table.getByRole("button", { name: "refund-window", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Stewardship · refund-window", exact: true });
    await expect(dialog.getByText("every 180 days")).toBeVisible();
    await expect(dialog.getByText("by lead@example.com")).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}

for (const width of [1400, 375]) {
  test(`a review shows the content and records the hash of the text shown at ${width}px, axe clean`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    await page.route("**/v1/stewardship.list", (route) => route.fulfill({ json: LIST }));
    await page.route("**/v1/stewardship.get", (route) => route.fulfill({ json: READ }));
    await page.route("**/v1/memory.get", (route) => route.fulfill({ json: MEMORY }));
    const sent: unknown[] = [];
    await page.route("**/v1/stewardship.review", (route) => {
      sent.push(route.request().postDataJSON());
      return route.fulfill({ json: { item: { ...LIST.items[3], state: "current" } } });
    });
    await page.goto("/admin/review_queue?tab=stewardship");
    const table = page.getByRole("table", { name: "Stewardship", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(4);

    // An unavailable item has no content to read, so its menu offers no review.
    await page.getByRole("button", { name: "Actions for old-runbook", exact: true }).click();
    await expect(page.getByRole("menuitem", { name: "Change steward…", exact: true })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Review…", exact: true })).toHaveCount(0);
    await page.keyboard.press("Escape");

    await page.getByRole("button", { name: "Actions for refund-window", exact: true }).click();
    await page.getByRole("menuitem", { name: "Review…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Review · refund-window", exact: true });
    await expect(dialog.getByRole("region", { name: "Content under review", exact: true })).toHaveText(MEMORY.value);
    await expect(dialog.getByText("Not verified.", { exact: true })).toBeVisible();
    const record = dialog.getByRole("button", { name: "Record review", exact: true });
    await expect(record).toBeDisabled();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await dialog.getByRole("radio", { name: "Still right", exact: true }).click();
    await record.click();
    await expect(dialog).toHaveCount(0);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      target_kind: "memory",
      target_key: "refund-window",
      agent: "-",
      result: "confirmed",
      if_match_sha256: SHA,
    });
  });
}

const DOCUMENT_ITEM = {
  target_kind: "document",
  target_key: "handbook/refunds.md",
  agent: "-",
  steward: "ana@example.com",
  responsible: "ana@example.com",
  review_every_days: 90,
  state: "never_reviewed",
  problem: null,
};
const DOCUMENT = {
  found: true,
  source_uri: "handbook/refunds.md",
  title: "Refunds",
  content: "A refund is paid within 30 days of delivery.",
  content_sha256: "d".repeat(64),
  coverage: { unit: "lines", total: 40, extracted: 38, failed: [], lost: ["tables"] },
};

test("a document's review shows what it covers and the coverage line, and records its hash, axe clean", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await installApi(page);
  const list = { ...LIST, items: [DOCUMENT_ITEM, ...LIST.items], counts: { ...LIST.counts, total: 5 } };
  await page.route("**/v1/stewardship.list", (route) => route.fulfill({ json: list }));
  await page.route("**/v1/stewardship.get", (route) =>
    route.fulfill({ json: { found: true, item: DOCUMENT_ITEM, reviews: [] } }),
  );
  await page.route("**/v1/knowledge.get", (route) => route.fulfill({ json: DOCUMENT }));
  const sent: unknown[] = [];
  await page.route("**/v1/stewardship.review", (route) => {
    sent.push(route.request().postDataJSON());
    return route.fulfill({ json: { item: { ...DOCUMENT_ITEM, state: "current" } } });
  });
  await page.goto("/admin/review_queue?tab=stewardship");
  const table = page.getByRole("table", { name: "Stewardship", exact: true });
  // The Item cell of a document shows its address and says what it is.
  const row = table.locator("tbody tr").filter({ hasText: DOCUMENT.source_uri });
  await expect(row.getByText("Document", { exact: true })).toBeVisible();

  await page.getByRole("button", { name: `Actions for ${DOCUMENT.source_uri}`, exact: true }).click();
  await page.getByRole("menuitem", { name: "Review…", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: `Review · ${DOCUMENT.source_uri}`, exact: true });
  const region = dialog.getByRole("region", { name: "Content under review", exact: true });
  await expect(region).toContainText(DOCUMENT.title);
  await expect(region).toContainText(DOCUMENT.content);
  await expect(dialog.getByText(/An edit to spacing or line breaks alone keeps the review\./)).toBeVisible();
  await expect(
    dialog.getByText("The extraction read 38 of 40 lines; not kept: tables. The text shown is what was read.", {
      exact: true,
    }),
  ).toBeVisible();
  expect(await sideways(page)).toBeLessThanOrEqual(0);
  expect(await violations(page)).toEqual([]);

  await dialog.getByRole("radio", { name: "Still right", exact: true }).click();
  await dialog.getByRole("button", { name: "Record review", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({
    target_kind: "document",
    target_key: DOCUMENT.source_uri,
    result: "confirmed",
    if_match_sha256: DOCUMENT.content_sha256,
  });
  expect(sent[0]).not.toHaveProperty("agent");
});
