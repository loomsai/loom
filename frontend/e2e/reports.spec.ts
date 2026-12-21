import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, pickOption, selectTrigger, SUITES } from "./fixtures";

// An opened problem report on the Review queue's Reports tab: the section that lists the
// corrections opened on it, the link from one to the Corrections tab, where it opens, the
// runs of its revision, and the action that starts a regression suite case from it.

const REPORT = "0123456789abcdef0123456789abcdef";
const CORRECTION = "cor-0123456789abcdef0123-01";

const ROW = {
  report_id: REPORT,
  version: 2,
  kind: "incorrect",
  state: "open",
  target_kind: "memory",
  target_key: "policy/refund-window",
  target_version_text: "1765000000000000123",
  reporter: "ana@example.com",
  assignee: "",
  created_at: "2026-11-02T10:00:00Z",
  updated_at: "2026-11-03T10:00:00Z",
};
const DETAIL = {
  ...ROW,
  target_changed: false,
  problem: "The window is 14 days.",
  run_id: "run-7",
  evidence: ["run:run-9"],
  target_readable: true,
  filed_by_me: false,
  target_agent: "support",
  target_user_id: "-",
  target_session_id: "-",
};
const LISTED = {
  correction_id: CORRECTION,
  state: "open",
  result: "",
  plan_state: "",
  plan_items: 0,
  applied_items: 0,
  opened_by: "host@example.com",
  attempt: 1,
  cost_usd: 0,
  interrupted: false,
  opened_at: "2026-11-03T10:30:00Z",
  updated_at: "2026-11-03T11:00:00Z",
};
const OPENED = {
  ...LISTED,
  limits: { max_stages: 20, max_refs: 50, max_usd: 2.5, max_idle_s: 3600 },
  inputs: [{ ref: `report:${REPORT}`, kind: "report", revision_text: "2", changed_since: false }],
  stages: [],
  actions: ["cancel"],
  action_reasons: { apply: "state" },
};

test("an opened report lists its correction, and the link opens it from the keyboard", async ({ page }) => {
  await installApi(page);
  // Registered after installApi, so these answer first.
  await page.route("**/v1/knowledge.reports.list", (route) => route.fulfill({ json: { reports: [ROW] } }));
  await page.route("**/v1/knowledge.reports.get", (route) => route.fulfill({ json: { found: true, report: DETAIL } }));
  const asked: unknown[] = [];
  await page.route("**/v1/knowledge.corrections.list", (route) => {
    asked.push(route.request().postDataJSON());
    return route.fulfill({ json: { items: [LISTED], next_cursor: "" } });
  });
  await page.route("**/v1/knowledge.corrections.get", (route) =>
    route.fulfill({ json: { found: true, correction: OPENED } }),
  );

  await page.goto(`/admin/review_queue?tab=reports&report=${REPORT}`);
  const dialog = page.getByRole("dialog", { name: "Problem report", exact: true });
  await expect(dialog.getByRole("heading", { name: "Corrections", exact: true })).toBeVisible();
  // The correction is named by where it stands: the dialog is about its report.
  const link = dialog.getByRole("link", { name: "Correction · Open", exact: true });
  await expect(link).toBeVisible();
  // The one read of the section names the report and its 20 rows.
  expect(asked).toHaveLength(1);
  expect(asked[0]).toMatchObject({ report_id: REPORT, limit: 20 });
  // The run and the run reference open the Runs page.
  await expect(dialog.getByRole("link", { name: "run-7", exact: true })).toHaveAttribute("href", /\/runs\?.*run=run-7/);
  await expect(dialog.getByRole("link", { name: "run:run-9", exact: true })).toHaveAttribute(
    "href",
    /\/runs\?.*run=run-9/,
  );
  expect(await violations(page)).toEqual([]);

  await link.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`tab=corrections&correction=${CORRECTION}`));
  await expect(page.getByRole("heading", { name: "Correction", exact: true })).toBeVisible();
  await expect(page.getByRole("dialog", { name: "Problem report", exact: true })).toHaveCount(0);
  // The correction's input is the link back to the report, named by what it is about.
  await expect(page.getByRole("link", { name: "Incorrect: policy/refund-window", exact: true })).toHaveAttribute(
    "href",
    new RegExp(`tab=reports&report=${REPORT}`),
  );
});

// The runs that were served the revisions of the item a report names: a fold of the opened
// report, read by the report's id when it opens.
test("an opened report unfolds the runs of its revision", async ({ page }) => {
  const revision = (version: string, over: Record<string, unknown>) => ({
    versions: [version],
    written_at: "2026-11-01T08:00:00.000Z",
    comparable: true,
    revision_recorded: true,
    first_served_at: "2026-11-01T09:00:00.000Z",
    last_served_at: "2026-11-02T08:00:00.000Z",
    receipts: 3,
    unlabelled_receipts: 0,
    runs: 1,
    runs_readable: 1,
    grades: { pass: 1, fail: 0, ungraded: 0 },
    reported: 1,
    retrieved_only: 0,
    reliance_unknown: 0,
    runs_elsewhere: 0,
    runs_ambiguous: 0,
    reports: { open: 0, closed: 0, ids: [] },
    resolved_reports: [],
    flags: [],
    runs_listed: [],
    session_runs: 0,
    readers: 2,
    statement: "The record holds 3 reads of it by 2 readers. 1 run read it.",
    ...over,
  });
  const SERVED = {
    found: true,
    kind: "memory",
    key: ROW.target_key,
    since: "2026-10-04T00:00:00Z",
    until: "2026-11-03T12:00:00Z",
    revisions: [
      revision("1765000000000000456", { resolved_reports: [REPORT] }),
      revision(ROW.target_version_text, { reports: { open: 1, closed: 0, ids: [REPORT] } }),
    ],
    revisions_total: 2,
    truncated: false,
    statement: "This report names the older of the 2 revisions of this memory that reads were served.",
    report: {
      report_id: REPORT,
      state: "open",
      target_version: ROW.target_version_text,
      resolution_revision: "1765000000000000456",
    },
    reason: "",
  };

  await installApi(page);
  // Registered after installApi, so these answer first.
  await page.route("**/v1/knowledge.reports.list", (route) => route.fulfill({ json: { reports: [ROW] } }));
  await page.route("**/v1/knowledge.reports.get", (route) => route.fulfill({ json: { found: true, report: DETAIL } }));
  await page.route("**/v1/knowledge.corrections.list", (route) =>
    route.fulfill({ json: { items: [], next_cursor: "" } }),
  );
  const asked: Record<string, unknown>[] = [];
  await page.route("**/v1/run.revision_runs", (route) => {
    asked.push(route.request().postDataJSON());
    return route.fulfill({ json: SERVED });
  });

  await page.goto(`/admin/review_queue?tab=reports&report=${REPORT}`);
  const dialog = page.getByRole("dialog", { name: "Problem report", exact: true });
  const fold = dialog.getByRole("button", { name: "Runs of this revision", exact: true });
  await expect(fold).toHaveAttribute("aria-expanded", "false");
  // Nothing is read until the section opens.
  expect(asked).toHaveLength(0);
  await fold.click();
  const table = dialog.getByRole("table", { name: "Served revisions", exact: true });
  await expect(table).toBeVisible();
  await expect(table.getByText("Reported", { exact: true }).first()).toBeVisible();
  await expect(table.getByText("Resolved here", { exact: true })).toBeVisible();
  // The read names the report, and neither a kind nor a key.
  expect(asked).toHaveLength(1);
  expect(asked[0]).toMatchObject({ report_id: REPORT, limit: 10 });
  expect(asked[0]).not.toHaveProperty("kind");
  expect(asked[0]).not.toHaveProperty("key");
  expect(await violations(page)).toEqual([]);
});

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

/** The Reports tab with the report open, and its dialog. */
async function openReport(page: Page, width: number) {
  await page.setViewportSize({ width, height: 900 });
  await installApi(page);
  // Registered after installApi, so these answer first.
  await page.route("**/v1/knowledge.reports.list", (route) => route.fulfill({ json: { reports: [ROW] } }));
  await page.route("**/v1/knowledge.reports.get", (route) => route.fulfill({ json: { found: true, report: DETAIL } }));
  await page.route("**/v1/knowledge.corrections.list", (route) =>
    route.fulfill({ json: { items: [], next_cursor: "" } }),
  );
  await page.goto(`/admin/review_queue?tab=reports&report=${REPORT}`);
  return page.getByRole("dialog", { name: "Problem report", exact: true });
}

// A maintainer who reads a report writes the case that would have caught it: the action
// lists the namespace's suites, and the chosen suite's page opens the Add case form on a
// new case that names the report.
for (const width of [1400, 375]) {
  test(`an opened report starts a suite case at ${width}px, axe clean and no sideways scroll`, async ({ page }) => {
    const dialog = await openReport(page, width);
    await dialog.getByRole("button", { name: "Add a suite case…", exact: true }).click();
    const picker = page.getByRole("dialog", { name: "Add a suite case", exact: true });
    const suite = selectTrigger(picker, "Suite");
    // The first suite listed is chosen, so Open suite always has a suite to open.
    await expect(suite).toContainText(SUITES[0].suite);
    expect(await picker.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    await suite.click();
    await expect(page.locator("[cui-select-item]")).toHaveText(SUITES.map((s) => s.suite));
    await page.locator(`[cui-select-item][data-value="${SUITES[1].suite}"]`).click();
    await expect(suite).toContainText(SUITES[1].suite);
    await pickOption(picker, "Suite", "finance");
    await expect(suite).toContainText("finance");
    await picker.getByRole("button", { name: "Open suite", exact: true }).click();

    // The suite's page opens the Add case form with the report in its group, and the
    // report's id has left the address.
    const form = page.getByRole("dialog", { name: "Add case", exact: true });
    const entry = form.getByRole("group", { name: "Entry 1", exact: true });
    await expect(entry.getByRole("radio", { name: "Report", exact: true })).toBeChecked();
    await expect(entry.getByLabel("Report id", { exact: true })).toHaveValue(REPORT);
    const address = new URL(page.url());
    expect(address.pathname).toBe("/admin/suites");
    expect(address.searchParams.get("suite")).toBe("finance");
    expect(address.searchParams.get("from_report")).toBeNull();
    expect(await form.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // Nothing was typed, so Escape closes the form with no question, and the page's
    // heading takes the focus: the control that opened the form left with the Review queue.
    await page.keyboard.press("Escape");
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeFocused();
    // The way back returns to the report.
    await page.getByRole("button", { name: "Back to Review queue", exact: true }).click();
    await expect(page.getByRole("dialog", { name: "Problem report", exact: true })).toBeVisible();
  });

  test(`a namespace with no suite says so in the suite picker at ${width}px, axe clean`, async ({ page }) => {
    const dialog = await openReport(page, width);
    await page.route("**/v1/knowledge.suites.list", (route) => route.fulfill({ json: { suites: [] } }));
    await dialog.getByRole("button", { name: "Add a suite case…", exact: true }).click();
    const picker = page.getByRole("dialog", { name: "Add a suite case", exact: true });
    await expect(picker.getByText("This namespace has no regression suite.", { exact: true })).toBeVisible();
    await expect(picker.getByRole("link", { name: "Open Regression suites", exact: true })).toBeVisible();
    await expect(picker.getByRole("button", { name: "Open suite", exact: true })).toHaveCount(0);
    expect(await picker.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}
