import { expect, test } from "@playwright/test";
import { violations } from "./axe";
import { installApi } from "./fixtures";

// A history version's change summary is read in full: a long tag beside other changes
// wraps instead of being cut, on the current version and on an older one.

const LONG_TAG = `owner:${"platform-reliability-ingest-lane-".repeat(5)}x`;

test("a history change summary wraps to show every change", async ({ page }) => {
  await installApi(page, { memoryRows: 1 });
  const base = {
    memory_id: "00000000-0000-0000-0000-000000000000",
    value: "Alert fired on the ingest lane",
    content_sha256: "s1",
    created_at: "2026-09-19T00:00:00Z",
    tombstoned_at: null,
    redacted_at: null,
    source_trace: "",
    status: "active",
    conflict_with: [],
  };
  const rows = [
    { ...base, version: 3, tags: ["alerts", LONG_TAG], pinned: true, confidence: 0.9 },
    { ...base, version: 2, tags: ["alerts"], pinned: false, confidence: 0.5, verified_at: "2026-09-19T00:00:00Z" },
    { ...base, version: 1, tags: [], pinned: false, confidence: 0.5 },
  ];
  await page.route("**/v1/memory.history", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ rows }) }),
  );

  await page.goto("/memories", { waitUntil: "domcontentloaded" });
  await page.locator("[data-memory-key]").first().click();
  const drawer = page.getByRole("dialog");
  await drawer.getByRole("button", { name: /History/ }).click();

  const summaries = drawer.getByTestId("history-change");
  await expect(summaries).toHaveCount(2);
  await expect(summaries.nth(0)).toHaveText(`tags +${LONG_TAG} · verification revoked · pinned · confidence 0.5 → 0.9`);
  await expect(summaries.nth(1)).toHaveText("tags +alerts · verified");
  for (const i of [0, 1]) {
    const fits = await summaries.nth(i).evaluate((el) => ({
      h: el.scrollHeight <= el.clientHeight + 1,
      w: el.scrollWidth <= el.clientWidth + 1,
    }));
    expect(fits).toEqual({ h: true, w: true });
  }
  // Every change is on screen, not cut: the summary spans more than one line.
  const box = await summaries.nth(0).boundingBox();
  const line = await summaries.nth(1).boundingBox();
  expect(box && line && box.height > line.height * 1.5).toBe(true);
});

// A key with more versions than one read lists: the drawer shows the newest twenty, says
// so, and reaches the rest by the server's cursor. A page that fails keeps the rows and
// offers the read again. Each row says its period and why it was redacted.

test("a long history pages to its older versions and says why one was redacted", async ({ page }) => {
  await installApi(page, { memoryRows: 1 });
  const MEMORY = "00000000-0000-0000-0000-000000000000";
  const version = (n: number, patch: Record<string, unknown> = {}) => ({
    memory_id: MEMORY,
    version: n,
    version_text: String(n),
    value: `Alert threshold ${n}`,
    content_sha256: `s${n}`,
    created_at: "2026-09-01T00:00:00Z",
    written_at: `2026-09-01T00:${String(n).padStart(2, "0")}:00Z`,
    tombstoned_at: null,
    redacted_at: null,
    source_trace: "",
    status: "active",
    conflict_with: [],
    tags: [],
    ...patch,
  });
  const amended = {
    amend: true,
    valid_basis: "stated",
    valid_from: "2026-08-01T00:00:00Z",
    valid_to: "2026-08-15T00:00:00Z",
  };
  const redacted = { value: null, redacted_at: "2026-09-02T00:00:00Z", redaction_reason: "card number|" };
  // Newest first: versions 25 down to 6, then 5 down to 1.
  const all = Array.from({ length: 25 }, (_, i) => {
    const n = 25 - i;
    return version(n, n === 21 ? amended : n === 3 ? redacted : {});
  });
  const bodies: Array<Record<string, unknown>> = [];
  let refuseOlder = true;
  await page.route("**/v1/memory.history", (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    bodies.push(body);
    const answer = (status: number, json: unknown) =>
      route.fulfill({ status, contentType: "application/json", body: JSON.stringify(json) });
    if (body.cursor !== "older") return answer(200, { rows: all.slice(0, 20), next_cursor: "older" });
    if (refuseOlder) {
      refuseOlder = false;
      return answer(503, { detail: { code: "UNAVAILABLE", message: "The store did not answer." } });
    }
    return answer(200, { rows: all.slice(20) });
  });

  await page.goto("/memories", { waitUntil: "domcontentloaded" });
  await page.locator("[data-memory-key]").first().click();
  const drawer = page.getByRole("dialog");
  const header = drawer.getByRole("button", { name: /History/ });
  await header.click();

  const rows = drawer.locator("[data-history-row]");
  await expect(rows).toHaveCount(20);
  await expect(drawer.getByRole("status").filter({ hasText: "Showing the newest" })).toHaveText(
    "Showing the newest 20 versions",
  );
  await expect(header).not.toContainText("versions");
  expect(bodies[0]).toMatchObject({ limit: 20 });
  expect(bodies[0]).not.toHaveProperty("cursor");
  // The amended version: its mark and the period it holds for.
  const period = drawer.getByTestId("history-period");
  await expect(period).toHaveCount(1);
  await expect(period.getByText("Amended period", { exact: true })).toBeVisible();
  await expect(period.getByText(/^Holds from .+ \(date stated\) to .+$/)).toBeVisible();
  expect(await violations(page)).toEqual([]);

  // The older page fails once: the rows stay, and the same control reads again.
  await drawer.getByRole("button", { name: "Show older versions" }).click();
  await expect(drawer.getByRole("alert")).toContainText("Older versions could not be read.");
  await expect(rows).toHaveCount(20);
  await expect(drawer.getByRole("button", { name: "Show older versions" })).toHaveCount(0);
  expect(await violations(page)).toEqual([]);

  await drawer.getByRole("button", { name: "Retry" }).click();
  await expect(rows).toHaveCount(25);
  expect(bodies.at(-1)).toMatchObject({ limit: 20, cursor: "older" });
  // Every version is loaded: the control and its sentence go, and the count is the total.
  await expect(drawer.getByRole("button", { name: "Retry" })).toHaveCount(0);
  await expect(drawer.getByText(/Showing the newest/)).toHaveCount(0);
  await expect(drawer.getByRole("alert")).toHaveCount(0);
  await expect(header).toContainText("25 versions");
  // The reason, without the bar the stored text ends with.
  await expect(drawer.getByTestId("history-redaction-reason")).toHaveText("Redacted: card number");
  // The control held the focus: the first version the page added takes it.
  await expect(drawer.locator(`[data-history-row="${MEMORY}:5"]`)).toBeFocused();
  expect(await violations(page)).toEqual([]);
});
