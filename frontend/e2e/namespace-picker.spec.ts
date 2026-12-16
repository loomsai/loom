import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { boxOf, CODE_NS, installApi, NAMESPACE } from "./fixtures";

// The header namespace picker with memory namespaces, code indexes and tracker records:
// the code and tracker groups fold, the open picker is axe-clean at desktop and phone
// width, and Up / Down rove over the options and the group buttons.

const row = (namespace: string, kind: string, role: string, description = "") => ({
  namespace,
  role,
  status: "active",
  visibility: "private",
  kind,
  description,
  joined_at: "2026-01-01T00:00:00Z",
  is_new: false,
});

const MINE = [
  row(NAMESPACE, "memory", "admin"),
  row("team-notes", "memory", "writer"),
  row("ops-runbooks", "memory", "viewer"),
  row(CODE_NS, "code", "jwt", "ClickHouse/ClickHouse @ master"),
  row("code-loom", "code", "jwt", "acme/loom @ main"),
  row("code-docs", "code", "jwt", "acme/docs @ main"),
  row("tracker-clickhouse", "qa", "viewer", "ClickHouse issues and PRs"),
];

async function openPicker(page: Page) {
  await installApi(page, { mine: MINE, claims: MINE.map((r) => r.namespace) });
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.getByRole("button", { name: /^Namespace: / }).click();
  const dialog = page.getByRole("dialog", { name: "Namespaces" });
  await expect(dialog).toBeVisible();
  return dialog;
}

for (const width of [1400, 375]) {
  test(`the open picker with code and tracker groups is axe-clean at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const dialog = await openPicker(page);
    const code = dialog.getByRole("button", { name: /^Repositories/ });
    await expect(code).toHaveAttribute("aria-expanded", "false");
    await code.click();
    await expect(dialog.getByRole("button", { name: /ClickHouse\/ClickHouse @ master/ })).toBeVisible();
    expect(await violations(page)).toEqual([]);
  });
}

test("Up and Down rove from the search field through the options and the group buttons", async ({ page }) => {
  const dialog = await openPicker(page);
  const search = dialog.getByRole("textbox", { name: "Search namespaces" });
  await expect(search).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await expect(dialog.getByRole("button", { name: new RegExp(`\\b${NAMESPACE}\\b`) })).toBeFocused();
  await page.keyboard.press("End");
  await expect(dialog.getByRole("button", { name: /^Tracker records/ })).toBeFocused();
  await page.keyboard.press("Enter");
  await page.keyboard.press("ArrowDown");
  await expect(dialog.getByRole("button", { name: /ClickHouse issues and PRs/ })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.getByRole("button", { name: /^Namespace: / })).toBeFocused();
});

test("an open name family is axe-clean, each member led by its description", async ({ page }) => {
  const family = ["A", "B", "C"].map((w) =>
    row(`group-${w.toLowerCase()}-shared`, "memory", "writer", `Workspace ${w}`),
  );
  await installApi(page, { mine: [...MINE, ...family], claims: MINE.map((r) => r.namespace) });
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.getByRole("button", { name: /^Namespace: / }).click();
  const dialog = page.getByRole("dialog", { name: "Namespaces" });
  const shared = dialog.getByRole("button", { name: /^group-…/ });
  await expect(shared).toHaveAttribute("aria-expanded", "false");
  await shared.click();
  await expect(dialog.getByRole("button", { name: /Workspace B/ })).toBeVisible();
  expect(await violations(page)).toEqual([]);
});

test("a collection is not in the open picker, which links to the Library instead", async ({ page }) => {
  const collections = [
    { ...row("col-research", "collection", "admin"), title: "Research" },
    row("col-handbook", "collection", "viewer"),
  ];
  await installApi(page, { mine: [...MINE, ...collections], claims: MINE.map((r) => r.namespace) });
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.getByRole("button", { name: /^Namespace: / }).click();
  const dialog = page.getByRole("dialog", { name: "Namespaces" });
  await expect(dialog.getByRole("button", { name: new RegExp(`\\b${NAMESPACE}\\b`) })).toBeVisible();
  await expect(dialog.getByText(/col-research|col-handbook|Research/)).toHaveCount(0);
  await dialog.getByRole("button", { name: "Open collections in the Library" }).click();
  await expect(page).toHaveURL(/\/library/);
});

test("a search opens the group it matches", async ({ page }) => {
  const dialog = await openPicker(page);
  await dialog.getByRole("textbox", { name: "Search namespaces" }).fill("loom");
  await expect(dialog.getByRole("button", { name: /^Repositories/ })).toHaveAttribute("aria-expanded", "true");
  await expect(dialog.getByRole("button", { name: /acme\/loom @ main/ })).toBeVisible();
  await expect(dialog.getByRole("button", { name: /^Tracker records/ })).toHaveCount(0);
});

// The list fades out over 24 px at an edge it can still scroll past; a row reached with
// the arrow keys stops clear of the fade, never under it.
test("a row reached with Down is scrolled clear of the list's fade", async ({ page }) => {
  // No shared name prefix: three that share one fold into a group of their own.
  const many = Array.from({ length: 30 }, (_, i) => row(`team${String(i).padStart(2, "0")}`, "memory", "writer"));
  await installApi(page, { mine: [...MINE, ...many], claims: [...MINE, ...many].map((r) => r.namespace) });
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  await page.waitForLoadState("networkidle");
  await page.getByRole("button", { name: /^Namespace: / }).click();
  const dialog = page.getByRole("dialog", { name: "Namespaces" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("textbox", { name: "Search namespaces" })).toBeFocused();
  await page.keyboard.press("ArrowDown");
  for (let i = 0; i < 14; i++) await page.keyboard.press("ArrowDown");
  const gap = await page.evaluate(() => {
    const row = document.activeElement as HTMLElement;
    const list = row.closest(".scroll-fade") as HTMLElement;
    const [r, l] = [row.getBoundingClientRect(), list.getBoundingClientRect()];
    return { scrolled: list.scrollTop > 0, below: l.bottom - r.bottom, above: r.top - l.top };
  });
  expect(gap.scrolled).toBe(true);
  expect(gap.below).toBeGreaterThanOrEqual(23);
  expect(gap.above).toBeGreaterThanOrEqual(23);
});

// Click UI's popover panel is a column flex aligned to the start: the list and the footer
// are stretched across it, so a row's hover and current fills and the separator span the
// popover, not the width of the longest name. A row spans the list less its scrollbar,
// which it has when the namespaces outgrow the panel.
for (const width of [1400, 375]) {
  test(`the list rows and the footer separator span the popover at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const dialog = await openPicker(page);
    const g = await dialog.evaluate((d) => {
      const list = d.querySelector(".scroll-fade") as HTMLElement | null;
      const current = d.querySelector(".ns-row[data-current]");
      const footer = d.querySelector(".border-t");
      if (!list || !current || !footer) return null;
      const box = (e: Element) => e.getBoundingClientRect().toJSON() as DOMRect;
      return { panel: box(d), list: box(list), inner: list.clientWidth, current: box(current), footer: box(footer) };
    });
    if (!g) throw new Error("picker not drawn");
    // The same inset either side: the panel's padding, less the 8 px the list bleeds into it.
    const left = g.list.x - g.panel.x;
    const right = g.panel.right - g.list.right;
    expect(Math.abs(left - right)).toBeLessThanOrEqual(1);
    expect(left).toBeLessThan(24);
    expect(g.current.x).toBeCloseTo(g.list.x, 0);
    expect(g.current.width).toBeCloseTo(g.inner, 0);
    expect(g.footer.width).toBeCloseTo(g.list.width, 0);
  });
}

// A long name truncates in the header, whole in a tooltip on hover and focus. The picker and the
// search share the row from the `md` breakpoint up: each keeps its floor (the search's is
// wider from `lg`, where the account name joins the right cluster) and the page never
// scrolls sideways.
for (const [width, searchFloor, kind] of [
  [1400, 160, "memory"],
  [1024, 160, "memory"],
  [768, 72, "memory"],
  // A code index's icon and badge take more of the trigger; its name still shows.
  [768, 72, "code"],
] as const) {
  test(`a long ${kind} namespace truncates and leaves the header search its width at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const long = `team-${"0123abcd-".repeat(8)}end`;
    await installApi(page, { mine: [row(long, kind, "admin")], claims: [long], savedNamespace: long });
    await page.goto("/memories");
    await expect(page.locator("main h1").first()).toBeVisible();
    const trigger = page.getByRole("button", { name: new RegExp(`^Namespace: ${long}`) });
    const name = trigger.getByText(long);
    await expect(name).toBeVisible();
    expect(await name.evaluate((el) => el.scrollWidth > el.clientWidth && el.clientWidth > 0)).toBe(true);
    expect((await boxOf(trigger)).width).toBeGreaterThanOrEqual(96);
    expect((await boxOf(page.locator("#header-search"))).width).toBeGreaterThanOrEqual(searchFloor);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    // Keyboard focus and hover each show the whole name.
    await trigger.focus();
    await expect(page.getByRole("tooltip")).toHaveText(long);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    await trigger.hover();
    await expect(page.getByRole("tooltip")).toHaveText(long);
    // The label already says the name: the tip is not read again as a description.
    await expect(trigger).not.toHaveAttribute("aria-describedby");
    // The open panel shuts the tip, and the button says the panel is open.
    await trigger.click();
    await expect(trigger).toHaveAttribute("data-state", "open");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  });
}

// The Ask AI button follows the search field: with the longest namespace the header still
// leaves the search its floor, so a later header item that crowds it fails here.
test("at 1280 px the header search keeps its floor beside the longest namespace", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  const long = `team-${"0123abcd-".repeat(8)}end`;
  await installApi(page, { mine: [row(long, "memory", "admin")], claims: [long], savedNamespace: long });
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  const launcher = page.locator('[data-focus-key="assistant-launcher"]');
  await expect(launcher).toHaveAccessibleName("Ask AI");
  await expect(page.locator("header").locator('[data-focus-key="assistant-launcher"]')).toHaveCount(1);
  expect((await boxOf(page.locator("#header-search"))).width).toBeGreaterThanOrEqual(160);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a namespace that fits has no tooltip on focus", async ({ page }) => {
  await installApi(page);
  await page.goto("/memories");
  await expect(page.locator("main h1").first()).toBeVisible();
  // Focus opens a tip at once; hover waits out the provider's delay, so focus is the check.
  await page.getByRole("button", { name: `Namespace: ${NAMESPACE}` }).focus();
  await expect(page.getByRole("tooltip")).toHaveCount(0);
});

// The footer's line says what a namespace holds in one line: a second would shrink the list.
for (const width of [1280, 375]) {
  test(`the picker footer's namespace line is one line high at ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const dialog = await openPicker(page);
    const hint = dialog.getByText("A namespace holds memories, code or tracker data.");
    await expect(hint).toBeVisible();
    const { content, line } = await hint.evaluate((el) => {
      const s = getComputedStyle(el);
      return {
        content: el.clientHeight - parseFloat(s.paddingTop) - parseFloat(s.paddingBottom),
        line: parseFloat(s.lineHeight),
      };
    });
    expect(content).toBeCloseTo(line, 0);
  });
}
