import { expect, test, type Locator, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, isRecord, NAMESPACE } from "./fixtures";

// Reads at another time, over mocked answers: the worked example of a correction on a
// memory's History section, the two times kept in the address, an answer that says what
// it may leave out, what a run was served beside what the memory says now, and the
// records of a schema with when each was recorded.

// The worked example: A held from the start, and a later correction recorded that B
// held in a middle period. The record times are before the first write, after it, and
// after the correction; the dates are before, inside and after the corrected period.
const A = "The harbour office opens at eight";
const B = "The harbour office opens at nine";
const BEFORE_FIRST_WRITE = "2030-03-01T08:00:00Z";
const AFTER_FIRST_WRITE = "2030-03-01T09:00:00Z";
const AFTER_CORRECTION = "2030-03-01T10:00:00Z";
// A record time too recent to be settled.
const UNSETTLED = "2030-03-01T10:00:30Z";
const EARLY = "2030-02-11";
const MIDDLE = "2030-02-15";
const LATE = "2030-02-25";

const NOTHING = "Nothing was recorded under this key at that time.";
const TOO_RECENT = "The time asked is too recent to be settled. Ask again shortly.";
const MAY_NOT_HAVE_SETTLED = "Writes near the time asked may not have settled yet.";

interface Row {
  asOf: string;
  knownAsOf: string;
  /** The text served, or null when the answer is a verdict alone. */
  value: string | null;
  verdict: string;
  /** What happened to the text since, as the server names it. */
  since?: "current" | "changed";
  /** What the dashboard shows where the value would be. */
  words?: string;
  gaps?: { kind: string; reason: string }[];
}

const ORACLE: Row[] = [
  { asOf: MIDDLE, knownAsOf: BEFORE_FIRST_WRITE, value: null, verdict: "no_recorded_assertion", words: NOTHING },
  { asOf: MIDDLE, knownAsOf: AFTER_FIRST_WRITE, value: A, verdict: "value", since: "current" },
  { asOf: MIDDLE, knownAsOf: AFTER_CORRECTION, value: B, verdict: "value", since: "changed" },
  { asOf: EARLY, knownAsOf: AFTER_CORRECTION, value: A, verdict: "value", since: "current" },
  { asOf: LATE, knownAsOf: AFTER_CORRECTION, value: A, verdict: "value", since: "current" },
];
const PENDING: Row = {
  asOf: MIDDLE,
  knownAsOf: UNSETTLED,
  value: null,
  verdict: "pending",
  words: TOO_RECENT,
  gaps: [{ kind: "memory", reason: "pending" }],
};
const SINCE_WORDS = { current: "unchanged since", changed: "changed since" };

const summaryOf = (row: Pick<Row, "asOf" | "knownAsOf">) =>
  `Memory as recorded at ${row.knownAsOf}, about ${row.asOf}.`;

function coverageOf(row: Pick<Row, "asOf" | "knownAsOf" | "gaps">) {
  const gaps = row.gaps ?? [];
  return {
    clock: "both",
    known_as_of: row.knownAsOf,
    as_of: row.asOf,
    namespace: NAMESPACE,
    complete: gaps.length === 0,
    kinds: [{ kind: "memory", level: "exact", retained_from: BEFORE_FIRST_WRITE }],
    gaps,
    summary: summaryOf(row),
  };
}

/** Answers every read that names a time; a read with none goes to the fixture's. */
async function routeReadsAtATime(page: Page, rows: Row[]) {
  const asked = (body: unknown) => {
    const sent = isRecord(body) ? body : {};
    const at = { asOf: String(sent.as_of ?? ""), knownAsOf: String(sent.known_as_of ?? "") };
    return { at, timed: Boolean(at.asOf || at.knownAsOf), key: String(sent.memory_key ?? "") };
  };
  const json = (body: unknown) => ({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
  await page.route("**/v1/memory.get", (route) => {
    const { at, timed, key } = asked(route.request().postDataJSON());
    if (!timed) return route.fallback();
    const row = rows.find((r) => r.asOf === at.asOf && r.knownAsOf === at.knownAsOf);
    if (!row) return route.fulfill({ status: 500, body: `no answer mocked for ${JSON.stringify(at)}` });
    return route.fulfill(
      json({
        memory_key: key,
        found: row.value !== null,
        verdict: row.verdict,
        value: row.value,
        since: row.since ?? null,
        recorded_at: row.value === null ? null : row.knownAsOf,
        coverage: coverageOf(row),
      }),
    );
  });
  // The Memories list behind the inspector reads the same times.
  await page.route("**/v1/memory.list", (route) => {
    const { at, timed } = asked(route.request().postDataJSON());
    if (!timed) return route.fallback();
    return route.fulfill(json({ entries: [], truncated: false, next_cursor: null, coverage: coverageOf(at) }));
  });
  await page.route("**/v1/namespace.history_coverage", (route) => {
    const { at } = asked(route.request().postDataJSON());
    return route.fulfill(json({ coverage: coverageOf(at) }));
  });
}

/** Opens the first memory's inspector with its History section open. */
async function openHistory(page: Page): Promise<Locator> {
  await page.goto("/memories", { waitUntil: "domcontentloaded" });
  await page.locator("[data-memory-key]").first().click();
  const drawer = page.getByRole("dialog");
  await drawer.getByRole("button", { name: /History/ }).click();
  await expect(drawer.getByLabel("As recorded at")).toBeVisible();
  return drawer;
}

async function show(drawer: Locator, row: Row) {
  await drawer.getByLabel("As recorded at").fill(row.knownAsOf);
  await drawer.getByLabel("About the date").fill(row.asOf);
  await drawer.getByRole("button", { name: "Show", exact: true }).click();
}

const timesInAddress = (page: Page) => {
  const query = new URL(page.url()).searchParams;
  return { knownAsOf: query.get("known_as_of"), asOf: query.get("as_of") };
};

test("the worked example answers on a memory's History section, and a reload keeps both times", async ({ page }) => {
  await installApi(page, { memoryRows: 1 });
  await routeReadsAtATime(page, ORACLE);
  const drawer = await openHistory(page);

  for (const row of ORACLE) {
    await show(drawer, row);
    const coverage = drawer.getByTestId("past-time-coverage");
    await expect(coverage).toContainText(summaryOf(row));
    await expect(coverage.getByText("complete", { exact: true })).toBeVisible();
    if (row.value === null) {
      await expect(drawer.getByTestId("past-time-verdict")).toHaveText(row.words ?? "");
      await expect(drawer.getByTestId("past-time-value")).toHaveCount(0);
    } else {
      const answer = drawer.getByTestId("past-time-value");
      await expect(answer.locator("pre")).toHaveText(row.value);
      // What happened to the text since is a badge beside it.
      await expect(answer.getByText(SINCE_WORDS[row.since ?? "current"], { exact: true })).toBeVisible();
    }
    await expect.poll(() => timesInAddress(page)).toEqual({ knownAsOf: row.knownAsOf, asOf: row.asOf });
  }

  // The two times are the address: a reload shows both inputs as they were, and the
  // list reads at them again.
  const last = ORACLE[ORACLE.length - 1];
  await page.reload({ waitUntil: "domcontentloaded" });
  const list = page.locator("main");
  await expect(list.getByLabel("As recorded at")).toHaveValue(last.knownAsOf);
  await expect(list.getByLabel("About the date")).toHaveValue(last.asOf);
  await expect(list.getByTestId("past-time-coverage")).toContainText(summaryOf(last));
  expect(timesInAddress(page)).toEqual({ knownAsOf: last.knownAsOf, asOf: last.asOf });

  // The memory is open again over the list, at the same times. "Today" clears both from
  // the address.
  await expect(drawer.getByLabel("As recorded at")).toHaveValue(last.knownAsOf);
  await expect(drawer.getByLabel("About the date")).toHaveValue(last.asOf);
  await drawer.getByRole("button", { name: "Today", exact: true }).click();
  await expect.poll(() => timesInAddress(page)).toEqual({ knownAsOf: null, asOf: null });
});

test("an answer that may miss a write is marked incomplete and lists its gap", async ({ page }) => {
  await installApi(page, { memoryRows: 1 });
  await routeReadsAtATime(page, [PENDING]);
  const drawer = await openHistory(page);
  await show(drawer, PENDING);

  await expect(drawer.getByTestId("past-time-verdict")).toHaveText(TOO_RECENT);
  const coverage = drawer.getByTestId("past-time-coverage");
  await expect(coverage).toContainText(summaryOf(PENDING));
  await expect(coverage.getByText("incomplete", { exact: true })).toBeVisible();
  await expect(coverage.getByText("complete", { exact: true })).toHaveCount(0);

  await coverage.getByRole("button", { name: "1 gap", exact: true }).click();
  const covered = page.getByLabel("What the answer covers");
  await expect(covered.getByLabel("What the answer may leave out").getByRole("listitem")).toHaveText([
    MAY_NOT_HAVE_SETTLED,
  ]);
  await expect(covered.getByLabel("Kinds of content").getByRole("listitem")).toHaveText([
    `memory: as held then, kept from ${BEFORE_FIRST_WRITE}`,
  ]);
});

// A run read one memory, which was edited after the run closed.
const SERVED_KEY = "harbour/office-hours";
const RELIANCE_AS_SERVED = {
  found: true,
  truncated: false,
  coverage: coverageOf({ asOf: "", knownAsOf: AFTER_CORRECTION }),
  items: [
    {
      namespace: NAMESPACE,
      kind: "memory",
      key: SERVED_KEY,
      state: "returned",
      revisions: [
        { versions: ["1789891200000000000"], match: "hash", served: { value: A, withheld: "", since: "changed" } },
      ],
      last_served_at: "2026-09-20T08:01:00.000Z",
      now: { found: true, value: B },
    },
  ],
};

test("a run shows the text it was served beside what the memory says now", async ({ page }) => {
  await installApi(page, { memoryRows: 8, knowledgeRows: 4, runRows: 6, profileRows: 3 });
  await page.route("**/v1/run.reliance", (route) => {
    const body: unknown = route.request().postDataJSON();
    if (!isRecord(body) || body.include_content !== true) return route.fallback();
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(RELIANCE_AS_SERVED),
    });
  });
  await page.goto("/runs?runs_tab=history");
  await page.locator("main table tbody button").first().click();
  const dialog = page.getByRole("dialog");
  const table = dialog.getByRole("table", { name: "What this run read" });
  await expect(table).toBeVisible();
  await expect(table.getByRole("columnheader", { name: "As served" })).toHaveCount(0);

  await dialog.getByRole("checkbox", { name: "Show as served" }).click();
  const headers = table.getByRole("columnheader");
  await expect(headers.filter({ hasText: "As served" })).toBeVisible();
  const names = (await headers.allTextContents()).map((name) => name.trim());
  const row = table.locator("tbody tr").filter({ hasText: SERVED_KEY });
  const served = row.locator("td").nth(names.indexOf("As served"));
  const now = row.locator("td").nth(names.indexOf("Now"));
  // The text of then under "As served", today's under "Now", and never the reverse.
  await expect(served).toContainText(A);
  await expect(served).not.toContainText(B);
  await expect(served.getByText("changed since", { exact: true })).toBeVisible();
  await expect(now).toContainText(B);
  await expect(now).not.toContainText(A);
});

// A schema's records at a time: one states its date, one does not.
const RECORDS_THEN = {
  truncated: false,
  coverage: coverageOf({ asOf: MIDDLE, knownAsOf: AFTER_CORRECTION }),
  rows: [
    {
      record_id: "00000000-0000-0000-0000-0000000000b1",
      memory_key: "invoice/A-1",
      record: { number: "A-1" },
      status: "active",
      valid_at: "2030-02-01T00:00:00Z",
      valid_to: null,
      recorded_at: "2030-03-01T09:30:00Z",
      since: "current",
      valid_basis: "stated",
    },
    {
      record_id: "00000000-0000-0000-0000-0000000000b2",
      memory_key: "invoice/A-2",
      record: { number: "A-2" },
      status: "active",
      valid_at: null,
      valid_to: null,
      recorded_at: "2030-03-01T09:45:00Z",
      since: "changed",
      valid_basis: "first_write",
    },
  ],
};

for (const width of [1400, 375]) {
  test(`records at a time show when each was recorded at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await installApi(page);
    const json = (body: unknown) => ({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    // The Structure tab's own reads: the fixture's answer for an op it does not know
    // carries none of their keys.
    const schema = {
      schema_id: "s1",
      name: "invoice",
      description: "",
      status: "active",
      fields: [{ name: "number", type: "string", required: true, identity: true }],
    };
    await page.route("**/v1/memory_schema.list", (route) => route.fulfill(json({ schemas: [schema] })));
    await page.route("**/v1/profile_schema.get", (route) =>
      route.fulfill(json({ found: false, json_schema: {}, updated_by: "", updated_at: null })),
    );
    await page.route("**/v1/namespace.list_ontology", (route) => route.fulfill(json({ entries: [] })));
    await page.route("**/v1/namespace.list_categories", (route) => route.fulfill(json({ categories: [] })));
    await page.route("**/v1/memory.record.conflicts", (route) => route.fulfill(json({ rows: [], truncated: false })));
    await page.route("**/v1/memory.record.query", (route) => {
      const body: unknown = route.request().postDataJSON();
      const timed = isRecord(body) && Boolean(body.known_as_of || body.as_of);
      return route.fulfill(json(timed ? RECORDS_THEN : { truncated: false, rows: [] }));
    });

    await page.goto("/settings?tab=structure", { waitUntil: "domcontentloaded" });
    await page.getByRole("button", { name: "Records", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Records of invoice" });
    await dialog.getByLabel("As recorded at").fill(AFTER_CORRECTION);
    await dialog.getByLabel("About the date").fill(MIDDLE);
    await dialog.getByRole("button", { name: "Show", exact: true }).click();

    const table = dialog.getByRole("table", { name: "Records of invoice" });
    const rows = table.locator("tbody tr");
    await expect(rows).toHaveCount(2);
    // Under 769 px the table is a list of cards with no header row.
    if (width > 768) await expect(table.getByRole("columnheader", { name: "Recorded", exact: true })).toBeVisible();
    for (const index of [0, 1]) await expect(rows.nth(index).locator("time")).toBeVisible();
    const stated = rows.filter({ hasText: "invoice/A-1" });
    const counted = rows.filter({ hasText: "invoice/A-2" });
    await expect(counted.getByText("no stated date", { exact: true })).toBeVisible();
    await expect(stated.getByText("no stated date", { exact: true })).toHaveCount(0);
    await expect(dialog.getByTestId("past-time-coverage")).toContainText(
      summaryOf({ asOf: MIDDLE, knownAsOf: AFTER_CORRECTION }),
    );

    if (width <= 768) {
      // The key takes the card's first line; the recorded time and its mark the second.
      const box = async (target: Locator) => {
        const found = await target.boundingBox();
        if (!found) throw new Error("no box");
        return found;
      };
      const card = await box(counted);
      const key = await box(counted.locator("td").nth(0));
      const recorded = await box(counted.locator("td").nth(1));
      expect(recorded.y).toBeGreaterThanOrEqual(key.y + key.height - 1);
      expect(recorded.x).toBeGreaterThanOrEqual(card.x);
      expect(recorded.x + recorded.width).toBeLessThanOrEqual(card.x + card.width + 1);
      expect(recorded.y + recorded.height).toBeLessThanOrEqual(card.y + card.height + 1);
    }
    expect(await violations(page)).toEqual([]);
  });
}
