import { expect, test, type Page } from "@playwright/test";
import { installApi } from "./fixtures";

// The sidebar, the phone tabs, the More sheet and the account menu: the toggle keeps the
// focus, the collapsed rail reads its counts, the current tab is marked, the More sheet's
// current tile is lighter than the tiles around it and has the accent icon, and Settings
// titles the document after its tab.

async function open(page: Page, path: string) {
  await installApi(page, { memoryRows: 8, knowledgeRows: 4, runRows: 6, profileRows: 3 });
  await page.goto(path);
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.waitForLoadState("networkidle");
}

test("the sidebar toggle keeps the focus when Enter collapses and expands the rail", async ({ page }) => {
  await open(page, "/memories");
  const toggle = page.getByRole("button", { name: "Collapse sidebar" });
  await toggle.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Expand sidebar" })).toBeFocused();
  await expect(page.getByRole("button", { name: "Expand sidebar" })).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Collapse sidebar" })).toBeFocused();
  await expect(page.getByRole("button", { name: "Collapse sidebar" })).toHaveAttribute("aria-expanded", "true");
});

test("the collapsed rail reads the review-queue and new-clients counts in the link names", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("loom_sidebar_collapsed", "1"));
  await installApi(page);
  // The badge sums what an admin settles: 2 open conflicts (4 conflicted rows) and 1 proposal.
  await page.route("**/v1/namespace.worklist", (r) =>
    r.fulfill({
      json: {
        kinds: [
          { kind: "conflict", total: 4, open_conflicts: 2, settle_role: "admin" },
          { kind: "proposal", total: 1, settle_role: "admin" },
        ],
      },
    }),
  );
  await page.route("**/v1/agents.connected", (r) => r.fulfill({ json: { new_count: 2 } }));
  await page.goto("/memories");
  await expect(page.getByRole("link", { name: "Review queue, 3" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Usage, 2 clients new in the last 24 hours" })).toBeVisible();
});

test("the account menu is named after who is signed in", async ({ page }) => {
  await open(page, "/memories");
  await page.getByRole("button", { name: /^Account: / }).click();
  await expect(page.getByRole("menu", { name: /^Signed in as .+, org / })).toBeVisible();
});

test("the rail's brand is Click UI's ClickHouse logo, which the build keeps", async ({ page }) => {
  // The build swaps Click UI's logo maps for one holding this logo alone (vite.config.ts).
  await open(page, "/memories");
  const logo = page.locator(".workspace-rail-brand svg[aria-label='clickhouse']");
  await expect(logo).toBeVisible();
  const fills = await logo.evaluate((el) => [...el.querySelectorAll("rect")].map((r) => r.getAttribute("fill")));
  expect(fills).toEqual(Array(5).fill("white"));
});

test("Settings titles the document after its open tab", async ({ page }) => {
  await open(page, "/settings");
  await expect(page).toHaveTitle("Tokens · Settings · Loom");
  await page.getByRole("tab", { name: "Memory" }).click();
  await expect(page).toHaveTitle("Memory · Settings · Loom");
});

test.describe("375 px", () => {
  test.use({ viewport: { width: 375, height: 812 } });

  test("the current phone tab has the rail's selected fill", async ({ page }) => {
    await open(page, "/memories");
    const fills = await page.evaluate(() => {
      const tab = document.querySelector<HTMLElement>(".workspace-mobile-nav a[aria-current='page']");
      const probe = document.createElement("div");
      probe.style.background = "var(--color-nav-selected)";
      document.body.append(probe);
      const want = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return { tab: tab ? getComputedStyle(tab).backgroundColor : "", want };
    });
    expect(fills.tab).toBe(fills.want);
  });

  test("the More sheet's current tile is lighter than the tiles around it", async ({ page }) => {
    await open(page, "/skills");
    await page.locator(".workspace-mobile-nav").getByRole("button", { name: "More" }).click();
    const ratio = await page.getByRole("dialog").evaluate((sheet) => {
      // Each tile's fill as the sheet shows it: a canvas draws it over the sheet's background.
      const ctx = document.createElement("canvas").getContext("2d") as CanvasRenderingContext2D;
      const luminance = (tile: Element) => {
        for (const fill of [getComputedStyle(sheet).backgroundColor, getComputedStyle(tile).backgroundColor]) {
          ctx.fillStyle = fill;
          ctx.fillRect(0, 0, 1, 1);
        }
        const lin = [...ctx.getImageData(0, 0, 1, 1).data.slice(0, 3)].map((c) =>
          c / 255 <= 0.04045 ? c / 255 / 12.92 : ((c / 255 + 0.055) / 1.055) ** 2.4,
        );
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
      };
      const current = luminance(sheet.querySelector("a[aria-current='page']") as Element);
      const rest = luminance(sheet.querySelector("nav a:not([aria-current])") as Element);
      return (current + 0.05) / (rest + 0.05);
    });
    expect(ratio).toBeGreaterThanOrEqual(1.1);
  });

  test("the More sheet's current tile has the accent icon, which a hovered tile does not get", async ({ page }) => {
    await open(page, "/skills");
    await page.locator(".workspace-mobile-nav").getByRole("button", { name: "More" }).click();
    const sheet = page.getByRole("dialog");
    await sheet.locator("nav a:not([aria-current])").first().hover();
    const colours = await sheet.evaluate((el) => {
      const probe = document.createElement("div");
      probe.style.color = "var(--color-accent)";
      document.body.append(probe);
      const accent = getComputedStyle(probe).color;
      probe.remove();
      const icon = (tile: string) => getComputedStyle(el.querySelector(`${tile} svg`) as Element).color;
      return { accent, current: icon("a[aria-current='page']"), hovered: icon("nav a:not([aria-current])") };
    });
    expect(colours.current).toBe(colours.accent);
    expect(colours.hovered).not.toBe(colours.accent);
  });
});
