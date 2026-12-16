import { expect, test } from "@playwright/test";
import { installApi } from "./fixtures";

// A /help address, the docs view of an earlier build: a bookmark of one, or a history entry
// that build pushed, opens its page and section on the docs site
// (docs/architecture/rolling-upgrades.md, rule 71).

const ADDRESS = "/help?page=guides/tokens-and-grants.md#revoke-and-rotate";
const SITE_PAGE = "https://loom.clickhouse.com/docs/guides/tokens-and-grants#revoke-and-rotate";

test.beforeEach(async ({ page }) => {
  await page.route("https://loom.clickhouse.com/**", (route) =>
    route.fulfill({ contentType: "text/html", body: "<title>Loom docs</title>" }),
  );
  await installApi(page);
});

test("a bookmarked address opens its page on the docs site", async ({ page }) => {
  await page.goto(ADDRESS);
  await expect(page).toHaveURL(SITE_PAGE);
});

test("an entry an earlier build pushed opens its page on the docs site on Back after a reload", async ({ page }) => {
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toHaveText("Memories");
  await page.evaluate((address) => history.pushState(null, "", address), ADDRESS);
  await page.evaluate(() => history.pushState(null, "", "/runs"));
  await page.reload();
  await expect(page.locator("main h1").first()).toHaveText("Runs");
  await page.goBack();
  await expect(page).toHaveURL(SITE_PAGE);
});
