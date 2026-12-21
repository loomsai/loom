import { expect, test, type Route } from "@playwright/test";
import { installApi } from "./fixtures";
import { violations } from "./axe";

// Library › Checks: the namespace's document check opened from the Library, a place of a
// finding opening its document's preview.

const CODES = [
  "anchor_broken",
  "anchor_invalid",
  "document_link_broken",
  "derived_from_gone",
  "anchor_precision_low",
  "near_duplicate_sections",
  "document_over_budget",
  "section_over_budget",
];
const BROKEN = "docs/runbooks/handbook-001.md";

const finding = (code: string, sections: Record<string, unknown>[] = []) => ({
  code,
  kind: "usage_heuristic",
  severity: sections.length ? "warning" : "info",
  rule_version: 1,
  source_op: "knowledge.inspect",
  count: sections.length,
  share: 0,
  population: null,
  sample_limit: 20,
  samples: sections.map((s) => s.source_uri),
  samples_complete: true,
  detail: `${code} detail`,
  remedy: `${code} remedy`,
  exceptions: "",
  uncertainty: "",
  ingested: 0,
  ingested_samples: [],
  sections,
  next_sample_cursor: null,
});

test("a place of a finding opens its document's preview", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4 });
  const asked: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.inspect", async (route: Route) => {
    asked.push(route.request().postDataJSON() as Record<string, unknown>);
    const place = {
      source_uri: BROKEN,
      section: "Drain",
      line: 7,
      detail: "link to `replay.md`: no Loom document there",
    };
    await route.fulfill({
      json: {
        findings: CODES.map((c) => finding(c, c === "document_link_broken" ? [place] : [])),
        coverage: { rules_run: CODES, rules_skipped: [], complete: true },
        skipped: [],
      },
    });
  });
  await page.goto("/documents?checks=1");
  const place = page.getByRole("button", { name: `${BROKEN} › Drain` });
  await expect(place).toBeVisible();
  expect(asked).toHaveLength(1);
  expect(await violations(page)).toEqual([]);
  await place.click();
  await expect(page.getByRole("heading", { name: "Runbook 1: lane 1 recovery" })).toBeVisible();
  await expect(page).toHaveURL(/[?&]doc=/);
});

test("the Checks toggle under the title row opens the check, and the title row keeps one line", async ({ page }) => {
  await installApi(page, { knowledgeRows: 4 });
  await page.route("**/v1/knowledge.inspect", (route: Route) =>
    route.fulfill({
      json: {
        findings: CODES.map((c) => finding(c)),
        coverage: { rules_run: CODES, rules_skipped: [], complete: true },
        skipped: [],
      },
    }),
  );
  await page.goto("/documents");
  const heading = page.getByRole("heading", { name: "Documents", level: 1 });
  const add = page.getByRole("button", { name: "Add document" });
  await expect(add).toBeVisible();
  // The title's actions stay beside the title rather than wrapping under it.
  const [title, action] = [await heading.boundingBox(), await add.boundingBox()];
  expect(action!.y).toBeLessThan(title!.y + title!.height);
  const toggle = page.getByRole("button", { name: "Checks" });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(page).toHaveURL(/[?&]checks=1/);
  await expect(page.locator(`#${await toggle.getAttribute("aria-controls")}`)).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

// At the suite's 1400 px viewport.
test("an open preview's header buttons, Leave out of content checks among them, end inside the dialog", async ({
  page,
}) => {
  await installApi(page, { knowledgeRows: 4 });
  await page.route("**/v1/knowledge.download**", (route) =>
    route.fulfill({ status: 200, contentType: "text/plain; charset=utf-8", body: "Drain the lane.\n" }),
  );
  await page.goto("/documents");
  await page
    .getByRole("button", { name: /^Preview / })
    .first()
    .click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("button", { name: "Leave out of content checks" })).toBeVisible();
  const edge = (await dialog.boundingBox())!;
  for (const name of ["Leave out of content checks", /^Download/]) {
    const box = (await dialog.getByRole("button", { name }).boundingBox())!;
    expect(box.x + box.width, `${name} ends inside the dialog`).toBeLessThanOrEqual(edge.x + edge.width);
  }
});
