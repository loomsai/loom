import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE, SUITES, suiteFixture } from "./fixtures";

// The Regression suites page: the namespace's suites in a Click UI Table (a list of cards
// under 769 px), New suite, one suite's selection and cases at its address with Publish,
// Retire, a past revision at its own address, the draft cases with their details and
// their dismissal, and a new case that names the run and the report it came from. At
// desktop and phone width it has rows, stays clean under axe and never scrolls the page
// sideways.

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

for (const width of [1400, 375]) {
  test(`Regression suites lists, opens and retires a suite at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first.
    const published: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.publish", (route) => {
      published.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: { written: true, conflict: false, revision: SUITES[0].revision + 1 } });
    });

    await page.goto("/admin/suites");
    await expect(page.getByRole("heading", { level: 1, name: "Regression suites", exact: true })).toBeVisible();
    const table = page.getByRole("table", { name: "Regression suites", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    // The retired suite says what it covers: nothing.
    await expect(table.getByText("Covers nothing", { exact: true })).toHaveCount(1);
    await expect(table.getByText("billing/plans/", { exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    // A row opens the suite at its own address.
    await table.getByRole("button", { name: "finance", exact: true }).click();
    await expect(page).toHaveURL(/[?&]suite=finance(&|$)/);
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    await expect(page.getByRole("list", { name: "Memory keys", exact: true }).getByRole("listitem")).toHaveCount(2);
    const cases = page.getByRole("table", { name: "Cases", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(3);
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    // A case opens with its expected answer and the origin runs it was served.
    await cases.getByRole("button", { name: "refund-window", exact: true }).click();
    const opened = page.getByRole("dialog", { name: "Edit case refund-window", exact: true });
    await expect(opened.getByLabel("Expected behaviour or rubric", { exact: true })).toHaveValue(
      "Thirty days from delivery.",
    );
    await expect(opened.getByRole("list", { name: "Origin runs", exact: true }).getByRole("listitem")).toHaveCount(1);
    expect(await violations(page)).toEqual([]);
    await opened.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(opened).toHaveCount(0);

    // Back restores the list with the focus on the row that was opened, and Retire asks
    // before it publishes.
    await page.getByRole("button", { name: "Back to Regression suites", exact: true }).click();
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(table.getByRole("button", { name: "finance", exact: true })).toBeFocused();
    await page.getByRole("button", { name: "Actions for finance", exact: true }).click();
    await page.getByRole("menuitem", { name: "Retire…", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Retire finance?", exact: true });
    await expect(
      dialog.getByText(
        "This suite will cover no key and no document. Its cases stay stored until the namespace is erased.",
      ),
    ).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(published).toEqual([]);
    await dialog.getByRole("button", { name: "Retire", exact: true }).click();
    await expect.poll(() => published.length).toBe(1);
    expect(published[0]).toMatchObject({
      suite: "finance",
      expected_revision: SUITES[0].revision,
      memory_keys: [],
      memory_key_prefixes: [],
    });
    expect((published[0].cases as unknown[]).length).toBe(3);
  });

  test(`Regression suites creates a suite, edits a case and publishes at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first: the first publish creates the
    // suite, the second writes the revision after the one the page read.
    const published: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.publish", (route) => {
      published.push(route.request().postDataJSON() as Record<string, unknown>);
      const revision = published.length === 1 ? 1 : SUITES[0].revision + 1;
      return route.fulfill({ json: { written: true, conflict: false, revision } });
    });

    await page.goto("/admin/suites");
    await page.getByRole("button", { name: "New suite", exact: true }).click();
    const created = page.getByRole("dialog", { name: "New suite", exact: true });
    await expect(created.getByText("The name cannot be changed.", { exact: false })).toBeVisible();
    await created.getByLabel("Name", { exact: true }).fill("finance");
    const addKey = created.getByRole("textbox", { name: "Add a memory key", exact: true });
    await addKey.fill("billing/tax");
    await addKey.press("Enter");
    await expect(created.getByRole("list", { name: "Memory keys", exact: true }).getByRole("listitem")).toHaveCount(1);
    await created.getByLabel("Case id", { exact: true }).fill("tax-rate");
    await created.getByLabel("Prompt", { exact: true }).fill("What is the tax rate?");
    await created.getByLabel("Expected behaviour or rubric", { exact: true }).fill("Twenty percent.");
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
    await created.getByRole("button", { name: "Create suite", exact: true }).click();
    await expect.poll(() => published.length).toBe(1);
    expect(published[0]).toMatchObject({
      suite: "finance",
      expected_revision: 0,
      memory_keys: ["billing/tax"],
      memory_key_prefixes: [],
    });

    // The suite opens at its address, with nothing to publish.
    await expect(page).toHaveURL(/[?&]suite=finance(&|$)/);
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Publish", exact: true })).toHaveAttribute("aria-disabled", "true");

    // An edit is an unpublished change until Publish, which lists it first.
    const cases = page.getByRole("table", { name: "Cases", exact: true });
    await cases.getByRole("button", { name: "refund-window", exact: true }).click();
    const form = page.getByRole("dialog", { name: "Edit case refund-window", exact: true });
    await expect(form.getByLabel("Case id", { exact: true })).toHaveAttribute("readonly", "");
    await form.getByLabel("Expected behaviour or rubric", { exact: true }).fill("Sixty days from delivery.");
    expect(await violations(page)).toEqual([]);
    await form.getByRole("button", { name: "Save case", exact: true }).click();
    await expect(cases.getByText("Edited", { exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await page.getByRole("button", { name: "Publish (1)", exact: true }).click();
    const confirm = page.getByRole("dialog", { name: "Publish finance?", exact: true });
    await expect(confirm.getByRole("list", { name: "Cases edited", exact: true }).getByRole("listitem")).toHaveCount(1);
    expect(await violations(page)).toEqual([]);
    expect(published).toHaveLength(1);
    await confirm.getByRole("button", { name: "Publish", exact: true }).click();
    await expect.poll(() => published.length).toBe(2);
    expect(published[1]).toMatchObject({ suite: "finance", expected_revision: SUITES[0].revision });
    const sent = published[1].cases as { case_id: string; expectation: string }[];
    expect(sent).toHaveLength(3);
    expect(sent.find((c) => c.case_id === "refund-window")?.expectation).toBe("Sixty days from delivery.");
    await expect(page.getByText(`Published revision ${SUITES[0].revision + 1}`, { exact: true })).toBeVisible();
  });
}

/** Revision 2 of the first suite, as a read that names it is answered. */
const PAST = {
  found: true,
  revision: 2,
  memory_keys: ["billing/refund-window"],
  memory_key_prefixes: [],
  cases: [
    {
      case_id: "refund-window",
      kind: "expect",
      prompt: "How long may a customer wait before asking for a refund?",
      expectation: "Twenty days from delivery.",
      withdrawn: "",
      origin: [{ namespace: NAMESPACE, run_id: "run-000041" }],
    },
  ],
  written_by: "human:alice",
  written_at: "2026-08-30T09:30:00Z",
};

const draft = (id: string, prompt: string, expectation: string) => ({
  case_id: id,
  case: { case_id: id, kind: "expect", prompt, expectation, withdrawn: "", origin: [] },
  drafted_by: "process:sa:support-bot",
  drafted_at: "2026-09-19T09:00:00Z",
});
const DRAFTS = [
  draft("draft-0a1b2c3d4e5f", "What is the late fee?", "Two percent a month."),
  draft("draft-1b2c3d4e5f6a", "When is an invoice due?", "Thirty days after it is sent."),
  draft("draft-2c3d4e5f6a7b", "Which currencies can an invoice use?", "Euro and US dollar."),
];

for (const width of [1400, 375]) {
  test(`A past revision is read-only and returns to the current one at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first: a read that names revision 2
    // gets it, and any other read is installApi's.
    await page.route("**/v1/knowledge.suites.get", (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      return body.revision === 2 ? route.fulfill({ json: PAST }) : route.fallback();
    });

    await page.goto("/admin/suites?suite=finance");
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    const select = page.getByLabel("Revision", { exact: true });
    await expect(select).toContainText("3 (current)");
    await select.click();
    await page.locator("[cui-select-item]").filter({ hasText: /^2$/ }).click();

    // The choice is an address, and its arrival puts the focus on the select.
    await expect(page).toHaveURL(/[?&]revision=2(&|$)/);
    await expect(page.getByText("Revision 2 of 3. Read-only.", { exact: true })).toBeVisible();
    await expect(page.getByLabel("Revision", { exact: true })).toBeFocused();
    await expect(page.getByRole("button", { name: /^Publish/ })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Add case", exact: true })).toHaveCount(0);
    const cases = page.getByRole("table", { name: "Cases", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(1);
    await expect(cases.getByText("Twenty days from delivery.", { exact: true })).toHaveCount(0);
    const toggle = cases.getByRole("button", { name: "refund-window", exact: true });
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(cases.getByText("Twenty days from delivery.", { exact: true })).toBeVisible();
    await expect(cases.getByRole("link", { name: "run-000041", exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await page.getByRole("button", { name: "Back to the current revision", exact: true }).click();
    await expect(page.getByRole("button", { name: "Publish", exact: true })).toBeVisible();
    await expect(page).not.toHaveURL(/revision=/);

    // A number the suite does not have says so, with the way back and no select.
    await page.goto("/admin/suites?suite=finance&revision=9");
    await expect(page.getByText("This suite has no revision 9.", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Back to the current revision", exact: true })).toBeVisible();
    await expect(page.getByLabel("Revision", { exact: true })).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });

  test(`A draft opens to its text and two drafts are dismissed together at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    await page.route("**/v1/knowledge.suites.get", (route) =>
      route.fulfill({ json: { ...suiteFixture("finance"), drafts: DRAFTS } }),
    );
    const dismissed: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.dismiss_drafts", (route) => {
      dismissed.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: { dismissed: 2 } });
    });

    await page.goto("/admin/suites?suite=finance");
    const drafts = page.getByRole("table", { name: "Draft cases", exact: true });
    await expect(drafts.locator("tbody tr")).toHaveCount(3);
    const details = drafts.getByRole("button", { name: `Details: ${DRAFTS[0].case_id}`, exact: true });
    await details.click();
    await expect(details).toHaveAttribute("aria-expanded", "true");
    await expect(drafts.getByText("Two percent a month.", { exact: true })).toBeVisible();
    await drafts.getByRole("checkbox", { name: `Select ${DRAFTS[0].case_id}`, exact: true }).click();
    await drafts.getByRole("checkbox", { name: `Select ${DRAFTS[2].case_id}`, exact: true }).click();
    await expect(page.getByText("2 selected", { exact: true })).toBeVisible();
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await page.getByRole("button", { name: "Dismiss selected…", exact: true }).click();
    const confirm = page.getByRole("dialog", { name: "Dismiss 2 drafts?", exact: true });
    await expect(confirm.getByText("A dismissed draft cannot be brought back.", { exact: true })).toBeVisible();
    expect(await violations(page)).toEqual([]);
    expect(dismissed).toEqual([]);
    await confirm.getByRole("button", { name: "Dismiss", exact: true }).click();
    await expect.poll(() => dismissed.length).toBe(1);
    expect(dismissed[0]).toMatchObject({
      suite: "finance",
      case_ids: [DRAFTS[0].case_id, DRAFTS[2].case_id],
    });
    await expect(drafts.locator("tbody tr")).toHaveCount(1);
    await expect(page.getByRole("heading", { level: 2, name: /^Draft cases/ })).toBeFocused();
    expect(dismissed).toHaveLength(1);
  });
}

// A proposal for a key the first suite covers, with the state the list serves on its row,
// and the results a runner recorded for its text: one case regressed, one could not run,
// one is unchanged.
const CHECKED = {
  memory_key: SUITES[0].memory_keys[0],
  memory_id: "proposal-refund-window",
  content_sha256: "c".repeat(64),
  agent: "billing-agent",
  actor: "process:sa:release-bot",
  value_preview: "A customer has sixty days to ask for a refund.",
  sensitivity: "",
  created_at: "2026-09-20T10:00:00Z",
  graded_passes: 2,
  graded_fails: 0,
  ready: "accept",
  checks: {
    suite: SUITES[0].suite,
    revision: SUITES[0].revision,
    state: "failed",
    passed: 1,
    failed: 1,
    unavailable: 1,
  },
};
const CHECKS = {
  covered: true,
  suite: SUITES[0].suite,
  revision: SUITES[0].revision,
  state: "failed",
  passed: 1,
  failed: 1,
  unavailable: 1,
  runner: "process:sa:eval-job",
  config: { model: "model-a", grader: "rubric", trials: "3 of 3" },
  recorded_at: "2026-09-21T08:00:00Z",
  earlier: 2,
  earlier_failed: 1,
  cases: [
    { case_id: "old-refund-window", kind: "must_not_state", baseline: "pass", candidate: "pass", change: "same" },
    {
      case_id: "plan-price-before-release",
      kind: "decline",
      baseline: "pass",
      candidate: "unavailable",
      change: "unavailable",
    },
    { case_id: "refund-window", kind: "expect", baseline: "pass", candidate: "fail", change: "regressed" },
  ],
  kinds: { expect: 1, decline: 1, must_not_state: 1 },
};

// The Suite checks panel of a proposal's review, in the Review queue: the state, the cases
// in a Click UI Table with the regressed one first, and a case opened to what it expects.
for (const width of [1400, 375]) {
  test(`A proposal's review shows its suite checks at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first.
    await page.route("**/v1/memory.proposals", (route) => route.fulfill({ json: { proposals: [CHECKED], total: 1 } }));
    await page.route("**/v1/memory.get_by_id", (route) =>
      route.fulfill({
        json: {
          found: true,
          memory_id: CHECKED.memory_id,
          namespace: NAMESPACE,
          memory_key: CHECKED.memory_key,
          content_sha256: CHECKED.content_sha256,
          value: "A customer has sixty days from delivery to ask for a refund.",
          version: 1,
          pinned: false,
          created_at: null,
        },
      }),
    );
    const asked: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.results", (route) => {
      asked.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: CHECKS });
    });
    // The case text is installApi's answer: only the request is kept here.
    const read: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.get", (route) => {
      read.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fallback();
    });

    await page.goto("/admin/review_queue?tab=proposals");
    await page.getByRole("button", { name: CHECKED.memory_key, exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Review proposal", exact: true });
    const checks = dialog.getByRole("region", { name: "Suite checks", exact: true });
    await expect(checks.getByText("1 failed", { exact: true })).toBeVisible();
    await expect(checks.getByText("2 earlier result sets, 1 failed", { exact: true })).toBeVisible();
    // The results are read for the hash the review read, and the cases once, at their revision.
    expect(asked).toEqual([
      expect.objectContaining({ memory_key: CHECKED.memory_key, content_sha256: CHECKED.content_sha256 }),
    ]);
    expect(read).toEqual([expect.objectContaining({ suite: CHECKS.suite, revision: CHECKS.revision })]);

    const cases = checks.getByRole("table", { name: "Case results", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(3);
    await expect(cases.locator("tbody tr").first()).toContainText("refund-window");
    await expect(cases.locator("tbody tr").first().getByText("Regressed", { exact: true })).toBeVisible();
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toHaveCount(0);
    const toggle = cases.getByRole("button", { name: "refund-window", exact: true });
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(cases.getByText("Thirty days from delivery.", { exact: true })).toBeVisible();
    await expect(
      checks.getByText("A pass says the candidate did not break these cases, and nothing about other questions."),
    ).toBeVisible();
    // The dialog holds its table: neither it nor the page scrolls sideways.
    expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}

// The cases of a held text, under the notice of the write a required suite refused, and a
// shared collection's suites, which open from the collection's menu in the Library.
const HELD_SHA = "51".repeat(32);
for (const width of [1400, 375]) {
  test(`A held document's notice opens its cases at ${width}px, axe clean and no sideways scroll`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so these answer first: the suite refuses the pasted text.
    await page.route("**/v1/knowledge.upsert", (route) =>
      route.fulfill({
        status: 409,
        json: {
          detail: {
            code: "CHECKS_REQUIRED",
            message: `'docs/refunds.md' is held by required regression suite '${CHECKS.suite}' (revision ${CHECKS.revision}, failed).`,
            held: [
              {
                source_uri: "docs/refunds.md",
                suite: CHECKS.suite,
                revision: CHECKS.revision,
                state: "failed",
                passed: 1,
                failed: 1,
                unavailable: 1,
                content_sha256: HELD_SHA,
              },
            ],
            held_total: 1,
          },
        },
      }),
    );
    const asked: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.results", (route) => {
      asked.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: CHECKS });
    });

    await page.goto("/documents");
    await page.getByRole("main").getByRole("button", { name: "Add document", exact: true }).first().click();
    const dialog = page.getByRole("dialog", { name: "Add document", exact: true });
    await dialog.getByRole("tab", { name: "Paste text", exact: true }).click();
    await dialog.getByLabel("Content", { exact: true }).fill("Refunds go to the lead.");
    await dialog.getByRole("textbox", { name: /^Source URI/ }).fill("docs/refunds.md");
    await dialog.getByRole("button", { name: "Add", exact: true }).click();
    await expect(dialog.getByRole("alert").getByText("Held by a required regression suite")).toBeVisible();
    // The fixture's reader administers the picked namespace: the cases are offered, and
    // nothing is read before they are opened.
    const show = dialog.getByRole("button", { name: `Show the cases of ${CHECKS.suite}`, exact: true });
    await expect(show).toHaveAttribute("aria-expanded", "false");
    expect(asked).toEqual([]);
    expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await show.click();
    const cases = dialog.getByRole("table", { name: "Case results", exact: true });
    await expect(cases.locator("tbody tr")).toHaveCount(3);
    await expect(cases.locator("tbody tr").first()).toContainText("refund-window");
    await expect(cases.locator("tbody tr").first().getByText("Regressed", { exact: true })).toBeVisible();
    await expect(show).toHaveAttribute("aria-expanded", "true");
    // One read, for the document's address and the hash the refusal named.
    expect(asked).toEqual([expect.objectContaining({ source_uri: "docs/refunds.md", content_sha256: HELD_SHA })]);
    expect(asked[0]).not.toHaveProperty("memory_key");
    // The dialog holds the table: neither it nor the page scrolls sideways.
    expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });

  test(`A collection's suites open from the Library at ${width}px, axe clean and no sideways scroll`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // The list is installApi's answer: only the request is kept here.
    const listed: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.list", (route) => {
      listed.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fallback();
    });

    await page.goto("/documents?collection=col-handbook");
    await page.getByRole("button", { name: "Actions for col-handbook", exact: true }).click();
    await page.getByRole("menuitem", { name: "Regression suites", exact: true }).click();
    await expect(page).toHaveURL(/\/admin\/suites\?.*suites_of=col-handbook(&|$)/);
    expect(new URL(page.url()).searchParams.get("collection")).toBeNull();
    await expect(page.getByRole("heading", { level: 1, name: "Regression suites", exact: true })).toBeVisible();
    // The page says whose suites it shows: the fixture's collection has no title, so its address.
    await expect(page.getByRole("status").filter({ hasText: "Regression suites of col-handbook." })).toBeVisible();
    const table = page.getByRole("table", { name: "Regression suites", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(SUITES.length);
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    expect(listed).toEqual([expect.objectContaining({ namespace: "col-handbook" })]);
    // The picked namespace is not what the page reads: no badge names it.
    await expect(page.getByRole("main").getByText(NAMESPACE, { exact: true })).toHaveCount(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);
  });
}

for (const width of [1400, 375]) {
  test(`A new case names where it came from at ${width}px, axe clean and no sideways scroll`, async ({ page }) => {
    const report = "0123456789abcdef0123456789abcdef";
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    // Registered after installApi, so this answers first.
    const published: Record<string, unknown>[] = [];
    await page.route("**/v1/knowledge.suites.publish", (route) => {
      published.push(route.request().postDataJSON() as Record<string, unknown>);
      return route.fulfill({ json: { written: true, conflict: false, revision: SUITES[0].revision + 1 } });
    });

    await page.goto("/admin/suites?suite=finance");
    await expect(page.getByRole("heading", { level: 1, name: "finance", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Add case", exact: true }).click();
    const form = page.getByRole("dialog", { name: "Add case", exact: true });
    await form.getByLabel("Case id", { exact: true }).fill("tax-rate");
    await form.getByLabel("Prompt", { exact: true }).fill("What is the tax rate?");
    await form.getByLabel("Expected behaviour or rubric", { exact: true }).fill("Twenty percent.");
    const group = form.getByRole("group", { name: "Came from (optional)", exact: true });
    await expect(
      group.getByText("Recorded when the case is first published. It cannot be added later.", { exact: true }),
    ).toBeVisible();
    await form
      .getByRole("group", { name: "Entry 1", exact: true })
      .getByLabel("Run id", { exact: true })
      .fill("run-000077");
    await group.getByRole("button", { name: "Add another", exact: true }).click();
    const second = form.getByRole("group", { name: "Entry 2", exact: true });
    // The new row takes the focus on its chosen kind.
    await expect(second.getByRole("radio", { name: "Run", exact: true })).toBeFocused();
    await second.getByRole("radio", { name: "Report", exact: true }).click();
    await second.getByLabel("Report id", { exact: true }).fill("abc123");

    // An id of the wrong shape is refused under its own field, and nothing is added.
    await form.getByRole("button", { name: "Add case", exact: true }).click();
    await expect(
      second.getByText("Enter the report's id: 32 characters, 0 to 9 and a to f.", { exact: true }),
    ).toBeVisible();
    expect(await form.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    expect(await sideways(page)).toBeLessThanOrEqual(0);
    expect(await violations(page)).toEqual([]);

    await second.getByLabel("Report id", { exact: true }).fill(report);
    await form.getByRole("button", { name: "Add case", exact: true }).click();
    await expect(form).toHaveCount(0);
    await page.getByRole("button", { name: "Publish (1)", exact: true }).click();
    const confirm = page.getByRole("dialog", { name: "Publish finance?", exact: true });
    await confirm.getByRole("button", { name: "Publish", exact: true }).click();
    await expect.poll(() => published.length).toBe(1);
    const sent = published[0].cases as { case_id: string; origin: unknown[] }[];
    expect(sent.find((c) => c.case_id === "tax-rate")?.origin).toEqual([
      { namespace: NAMESPACE, run_id: "run-000077", report_id: "" },
      { namespace: NAMESPACE, run_id: "", report_id: report },
    ]);
  });
}
