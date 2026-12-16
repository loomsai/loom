import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// The Events tab of the Audit log: its actor, event type and period filters are applied by
// the server and held in the address, and the tab says when its list may be incomplete.

type Body = { actor?: string[]; event_type?: string; since?: string };

const EVENTS = Array.from({ length: 6 }, (_, i) => ({
  ts: `2026-09-19T${String(20 - i).padStart(2, "0")}:00:00Z`,
  event_type: i % 2 ? "memory.delete" : "memory.set",
  actor: i % 3 ? "alice@example.com" : "alert-bot",
  namespace: "team-alerts",
  subject: JSON.stringify({ memory_key: `alerts/lane-${i}` }),
  request_id: `req-${i}`,
}));

/** `audit.list` answered as the server answers it: the rows of the actors and the event
 *  type asked for. `behind` is a server that does not know `actor`: it serves every actor
 *  and names the input in `ignored_args`. The bodies taken, in order. */
async function auditApi(page: Page, behind = false): Promise<Body[]> {
  await installApi(page);
  const bodies: Body[] = [];
  // Registered after installApi, so this answers first.
  await page.route("**/v1/audit.list", (r) => {
    const body = r.request().postDataJSON() as Body;
    bodies.push(body);
    const actors = behind ? undefined : body.actor;
    const rows = EVENTS.filter(
      (e) => (!actors || actors.includes(e.actor)) && (!body.event_type || body.event_type === e.event_type),
    );
    return r.fulfill({
      json: { rows, next_cursor: null, ...(behind && body.actor ? { ignored_args: ["actor"] } : {}) },
    });
  });
  return bodies;
}

/** Neither the document nor the scrolling main is wider than the window. */
async function sideways(page: Page): Promise<number> {
  return page.evaluate(() => {
    const main = document.getElementById("main");
    const doc = document.documentElement.scrollWidth - window.innerWidth;
    return Math.max(doc, main ? main.scrollWidth - main.clientWidth : 0);
  });
}

const toolbarOf = (page: Page) => page.getByRole("search", { name: "Filter audit events" });
const rowsOf = (page: Page) => page.getByRole("table", { name: "Audit events" }).locator("tbody tr");

test("Only this actor filters on the server, and removing its chip returns focus to the search field", async ({
  page,
}) => {
  const bodies = await auditApi(page);
  await page.goto("/admin/activity");
  await expect(rowsOf(page)).toHaveCount(6);
  const first = rowsOf(page).first();
  await first.getByRole("button", { name: "Details" }).click();
  await expect(first.getByText("req-0", { exact: true })).toBeVisible();
  await expect(first.getByRole("button", { name: "Copy the request id" })).toHaveText("Copy");
  expect(await violations(page)).toEqual([]);

  await first.getByRole("button", { name: "Only this actor" }).click();
  const remove = toolbarOf(page).getByRole("button", { name: "Remove filter: actor alert-bot" });
  // The button pressed left with its row: focus is on the chip it made.
  await expect(remove).toBeFocused();
  await expect(toolbarOf(page).getByText("Actor: alert-bot")).toBeVisible();
  await expect(rowsOf(page)).toHaveCount(2);
  expect(bodies.at(-1)?.actor).toEqual(["alert-bot"]);
  expect(await violations(page)).toEqual([]);

  await remove.click();
  await expect(page.getByRole("textbox", { name: "Filter audit events" })).toBeFocused();
  await expect(rowsOf(page)).toHaveCount(6);
  expect(bodies.at(-1)).not.toHaveProperty("actor");
});

test("the address keeps the period, the actor and the event across a reload", async ({ page }) => {
  const bodies = await auditApi(page);
  const holds = async () => {
    await expect(toolbarOf(page).getByRole("button", { name: "Remove filter: actor alert-bot" })).toBeVisible();
    await expect(toolbarOf(page).getByRole("button", { name: "Remove filter: event Memory set" })).toBeVisible();
    const query = new URL(page.url()).searchParams;
    expect([query.get("period"), query.get("actor"), query.get("event")]).toEqual(["30", "alert-bot", "memory.set"]);
  };
  await page.goto("/admin/activity?period=30&actor=alert-bot&event=memory.set");
  await holds();
  const before = bodies.length;
  await page.reload();
  await holds();
  await expect.poll(() => bodies.length).toBeGreaterThan(before);
  // The first read after the reload asks for all three.
  const body = bodies[before];
  expect(body.actor).toEqual(["alert-bot"]);
  expect(body.event_type).toBe("memory.set");
  expect(Math.round((Date.now() - new Date(String(body.since)).getTime()) / 86_400_000)).toBe(30);
  await expect(rowsOf(page)).toHaveCount(1);
});

test("the log says when events may not have been written", async ({ page }) => {
  await auditApi(page);
  await page.route("**/v1/health", (r) =>
    r.fulfill({
      json: {
        status: "ok",
        problems: [
          {
            code: "audit_writes_dropped",
            severity: "warn",
            message: "3 audit rows could not be written by this process.",
            fix: "Read the server log for the insert that failed.",
          },
        ],
      },
    }),
  );
  await page.goto("/admin/activity");
  const banner = page.getByTestId("problems-banner");
  await expect(banner).toBeVisible();
  const notice = page.getByRole("tabpanel").getByRole("status").filter({ hasText: "This log may be incomplete." });
  await expect(notice).toHaveText(
    "This log may be incomplete. Some audit events could not be written, so they may be missing from this list. The problem notice on this page says what to do.",
  );
  // Above the toolbar.
  const noticeBox = await notice.boundingBox();
  const toolbarBox = await toolbarOf(page).boundingBox();
  expect(noticeBox && toolbarBox && noticeBox.y + noticeBox.height <= toolbarBox.y).toBe(true);
  await expect(rowsOf(page)).toHaveCount(6);
  expect(await violations(page)).toEqual([]);

  await banner.getByRole("button", { name: "Dismiss for this session" }).click();
  await expect(banner).toHaveCount(0);
  // Nothing on the page says what to do now: the sentence that pointed there is gone.
  await expect(notice).toHaveText(
    "This log may be incomplete. Some audit events could not be written, so they may be missing from this list.",
  );
});

test("a server a release behind is named", async ({ page }) => {
  const bodies = await auditApi(page, true);
  await page.goto("/admin/activity?actor=alert-bot");
  await expect(page.getByRole("status").filter({ hasText: "This server is a release behind" })).toHaveText(
    "This server is a release behind and ignored the actor filter. The list shows every actor.",
  );
  // The rows are drawn as answered, under the chip that was sent.
  await expect(rowsOf(page)).toHaveCount(6);
  await expect(toolbarOf(page).getByText("Actor: alert-bot")).toBeVisible();
  expect(bodies.at(-1)?.actor).toEqual(["alert-bot"]);
  expect(await violations(page)).toEqual([]);
});

for (const width of [1400, 375]) {
  test.describe(`${width} px`, () => {
    test.use({ viewport: { width, height: 900 } });
    test("the toolbar stays one 48 px row with two chips, and the page does not scroll sideways", async ({ page }) => {
      await auditApi(page);
      await page.goto("/admin/activity?actor=alert-bot&event=memory.set");
      // On a phone the filters sit in the row under the bar.
      await expect(page.getByRole("button", { name: "Remove filter: actor alert-bot" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Remove filter: event Memory set" })).toBeVisible();
      await expect(rowsOf(page)).toHaveCount(1);
      const box = await toolbarOf(page).boundingBox();
      expect(box?.height).toBe(48);
      expect(box && box.x >= 0 && box.x + box.width <= width).toBe(true);
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      expect(await violations(page)).toEqual([]);
    });
  });
}
