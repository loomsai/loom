import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, LOADED_ROW } from "./fixtures";

// The Library's Holds hidden text filter beside a document whose original hid text: drawn
// once, inside the page (in the Filters menu under the title, on a phone in the View menu), and
// leaving the search and the first row where the list rules put them, on a desktop and on a
// phone.

const ROWS = Array.from({ length: 6 }, (_, i) => ({
  source_uri: `docs/runbooks/handbook-${String(i).padStart(3, "0")}.md`,
  title: `Runbook ${i}: lane ${i % 5} recovery`,
  description: "Steps to drain, re-point and replay a stalled ingest lane.",
  tags: ["ops", "runbook"],
  ingested_at: "2026-09-19T00:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: true,
  blob_size: 4096,
  blob_content_type: "text/markdown",
  original_filename: `handbook-${i}.md`,
  hidden_checked: true,
  holds_hidden_text: i === 0,
}));

async function open(page: Page) {
  await installApi(page, { knowledgeRows: ROWS.length });
  await page.route("**/v1/knowledge.list", (route) =>
    route.fulfill({ json: { rows: ROWS, total: ROWS.length, next_cursor: null } }),
  );
  await page.goto("/documents");
  await expect(page.locator(LOADED_ROW).first()).toBeVisible();
}

async function inside(page: Page, name: string, role: "menuitemcheckbox" | "button") {
  const main = (await page.locator("main").boundingBox())!;
  const box = (await page.getByRole(role, { name, exact: true }).boundingBox())!;
  expect(box.x, `${name} starts inside the page`).toBeGreaterThanOrEqual(main.x);
  expect(box.x + box.width, `${name} ends inside the page`).toBeLessThanOrEqual(main.x + main.width);
}

for (const { width, height, touch, top } of [
  { width: 1400, height: 900, touch: false, top: 300 },
  { width: 375, height: 812, touch: true, top: 360 },
]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height }, hasTouch: touch, isMobile: touch });

    test("the filter is drawn once inside the page, and the search and the first row keep their room", async ({
      page,
    }) => {
      await open(page);
      await expect(page.locator(LOADED_ROW).first().getByText("Hidden text", { exact: true })).toBeVisible();
      await page.getByRole("button", { name: touch ? "View" : "Filters", exact: true }).click();
      await expect(page.getByText("Holds hidden text", { exact: true })).toHaveCount(1);
      await expect(page.getByRole("menuitemcheckbox", { name: "Holds hidden text" })).toHaveCount(1);
      await inside(page, "Holds hidden text", "menuitemcheckbox");
      await page.keyboard.press("Escape");
      await inside(page, "Find a passage", "button");
      if (width > 640) {
        expect((await page.getByLabel("Search documents").boundingBox())!.width).toBeGreaterThanOrEqual(250);
      }
      const fit = await page.getByLabel("Search documents").evaluate((el) => {
        const input = el as HTMLInputElement;
        const css = getComputedStyle(input);
        const ctx = document.createElement("canvas").getContext("2d")!;
        ctx.font = `${css.fontWeight} ${css.fontSize} ${css.fontFamily}`;
        const room = input.clientWidth - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight);
        return { text: ctx.measureText(input.placeholder).width, room };
      });
      expect(fit.text, "the search's placeholder fits its field").toBeLessThanOrEqual(fit.room);
      expect((await page.locator(LOADED_ROW).first().boundingBox())!.y).toBeLessThanOrEqual(top);
      expect(await violations(page)).toEqual([]);
    });
  });
}
