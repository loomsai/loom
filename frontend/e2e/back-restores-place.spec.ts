import { expect, test, type Page } from "@playwright/test";
import { installApi, NAMESPACE } from "./fixtures";
import { violations } from "./axe";

// Reading something keeps you where you are, and Back puts you back. A memory's
// entity opens a popover in the drawer; "Open in Graph" is a new history entry that offers
// "Back to memory <key>"; Back restores the list's scroll, reopens the drawer on that memory
// and focuses the entity chip. The open memory is the URL, so a reload reopens it. Run at
// desktop and phone widths.

const ENTITY = "rate limiting";

/** memory.get, memory.related and facts.related for a memory that names two entities. */
async function entityApi(page: Page) {
  await page.route("**/v1/memory.get", async (route) => {
    const body = route.request().postDataJSON() as {
      memory_key: string;
      agent?: string;
      user_id?: string;
      session_id?: string;
    };
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        found: true,
        memory_key: body.memory_key,
        value: `The public API allows 100 requests a minute (${body.memory_key}).`,
        memory_type: "semantic",
        confidence: 1,
        version: 1,
        pinned: false,
        tags: ["api"],
        created_at: "2026-09-19T00:00:00Z",
        updated_at: "2026-09-19T00:00:00Z",
        status: "active",
        // the selected writer, so the inspector finds the row it asked for
        agent: body.agent ?? "alert-bot",
        user_id: body.user_id ?? "-",
        session_id: body.session_id ?? "-",
        entities: [ENTITY, "redis"],
        recall_count: 0,
        last_recalled_at: null,
      }),
    });
  });
  await page.route("**/v1/memory.related", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        results: [
          { memory_key: "alerts/2026-09-19/0003", shared_entities: [ENTITY], overlap_count: 1 },
          { memory_key: "alerts/2026-09-19/0004", shared_entities: ["redis"], overlap_count: 1 },
        ],
        source_entities: [ENTITY, "redis"],
        reason: "",
      }),
    }),
  );
  await page.route("**/v1/facts.related", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        entity: ENTITY,
        related: [
          { entity: "token bucket", co_occur: 4, role: "both" },
          { entity: "redis", co_occur: 2, role: "both" },
        ],
      }),
    }),
  );
}

const mainScroll = (page: Page) => page.locator("main#main").evaluate((m) => m.scrollTop);

for (const width of [1400, 375]) {
  test.describe(`at ${width} px`, () => {
    test.use({ viewport: { width, height: 760 } });

    test("an entity opens in place, Open in Graph pushes, and Back restores scroll, drawer and focus", async ({
      page,
    }, testInfo) => {
      await installApi(page, { memoryRows: 60 });
      await entityApi(page);
      await page.goto("/memories", { waitUntil: "domcontentloaded" });
      await expect(page.locator("[data-memory-open]").first()).toBeVisible();

      // Down the list, then open a card that is on screen there.
      await page.locator("main#main").evaluate((m) => m.scrollTo({ top: 1200 }));
      expect(await mainScroll(page)).toBeGreaterThan(600);
      const key = await page.evaluate(() => {
        const main = document.getElementById("main")!.getBoundingClientRect();
        const cards = [...document.querySelectorAll<HTMLElement>("[data-memory-key]")];
        const seen = cards.find((c) => {
          const r = c.getBoundingClientRect();
          return r.top > main.top + 120 && r.bottom < main.bottom;
        });
        return seen?.getAttribute("data-memory-key") ?? "";
      });
      expect(key).not.toBe("");
      await page.locator(`[data-memory-key="${key}"] [data-memory-open]`).click();
      const drawer = page.getByRole("dialog", { name: key });
      await expect(drawer).toBeVisible();
      expect(new URL(page.url()).searchParams.get("memory")).toBe(key);

      // The popover: what the entity is, where else it is mentioned, its neighbours.
      await drawer.getByRole("link", { name: `Entity ${ENTITY}` }).click();
      const pop = page.getByRole("dialog", { name: `Entity ${ENTITY}` });
      await expect(pop.getByText("Mentioned in 2 memories")).toBeVisible();
      await expect(pop.getByText("token bucket")).toBeVisible();
      await expect(pop.getByRole("button", { name: "alerts/2026-09-19/0003" })).toBeFocused();
      const box = await pop.boundingBox();
      expect(box && box.width <= 360 && box.x >= 0 && box.x + box.width <= width).toBe(true);
      expect(await violations(page)).toEqual([]);
      await page.screenshot({ path: testInfo.outputPath(`entity-popover-${width}.png`) });

      // Escape closes only the popover and hands the focus back.
      await page.keyboard.press("Escape");
      await expect(pop).toBeHidden();
      await expect(drawer).toBeVisible();
      await expect(drawer.getByRole("link", { name: `Entity ${ENTITY}` })).toBeFocused();

      // Open in Graph: a pushed entry with the way back above the toolbar.
      const left = await mainScroll(page);
      expect(left).toBeGreaterThan(600);
      await drawer.getByRole("link", { name: `Entity ${ENTITY}` }).click();
      await pop.getByRole("link", { name: "Open in Graph" }).click();
      await expect(page).toHaveURL(new RegExp(`/graph\\?namespace=${NAMESPACE}&seed=rate\\+limiting$`));
      const back = page.getByRole("button", { name: `Back to memory ${key}` });
      await expect(back).toBeVisible();
      await expect(page.getByRole("heading", { level: 1, name: "Graph" })).toBeFocused();
      await expect(page.locator("#loom-nav-status")).toHaveText(`Graph, walked from ${ENTITY}`);
      await page.screenshot({ path: testInfo.outputPath(`graph-back-${width}.png`) });

      // Back: the list where it was, the drawer on that memory, the focus on the chip.
      await back.click();
      await expect(page).toHaveURL(new RegExp(`/memories\\?namespace=${NAMESPACE}&memory=${encodeURIComponent(key)}$`));
      await expect(page.getByRole("dialog", { name: key })).toBeVisible();
      await expect(page.getByRole("link", { name: `Entity ${ENTITY}` })).toBeFocused();
      await expect.poll(() => mainScroll(page)).toBe(left);

      // A reload reopens the same memory.
      await page.reload({ waitUntil: "domcontentloaded" });
      await expect(page.getByRole("dialog", { name: key })).toBeVisible();
    });

    test("the drawer footer is one row: Edit, Ask about this, More and Delete; two on a phone", async ({
      page,
    }, testInfo) => {
      await installApi(page, { memoryRows: 3 });
      await entityApi(page);
      await page.goto("/memories?memory=alerts%2F2026-09-19%2F0001", { waitUntil: "domcontentloaded" });
      const drawer = page.getByRole("dialog", { name: "alerts/2026-09-19/0001" });
      const footer = drawer.locator("footer");
      await expect(footer.getByRole("button", { name: "More actions" })).toBeVisible();
      const h = await footer.evaluate((f) => f.getBoundingClientRect().height);
      // A phone-wide drawer wraps the footer, Ask about this on the first row beside Edit.
      expect(h).toBeLessThanOrEqual(width < 640 ? 110 : 60);
      const top = async (name: string) => (await footer.getByRole("button", { name }).boundingBox())?.y;
      expect(await top("Ask AI about this memory")).toBe(await top("Edit"));
      await footer.getByRole("button", { name: "More actions" }).click();
      const menu = page.getByRole("menu", { name: "More actions" });
      await expect(menu.getByRole("menuitem", { name: "Copy as text", exact: true })).toBeVisible();
      // Every item reads in full on a phone.
      const cut = await menu
        .getByRole("menuitem")
        .evaluateAll((items) => items.filter((i) => i.scrollWidth > i.clientWidth + 1).map((i) => i.textContent));
      expect(cut).toEqual([]);
      expect(await violations(page)).toEqual([]);
      await page.screenshot({ path: testInfo.outputPath(`drawer-more-${width}.png`) });
    });
  });
}

// A search hit of another namespace opens its memory there, and the memory's source
// conversation opens in Conversations as a new entry that names the thread's namespace while
// the page keeps its own. Back returns to the drawer; Forward reopens the thread, read in its
// namespace again. Found by the Memories search, the entry is another page's; found by the
// header's search on Conversations, it is a move inside one page.
for (const from of ["Memories", "Conversations"] as const) {
  test(`Back and Forward reopen a conversation opened from another namespace's memory, found on ${from}`, async ({
    page,
  }) => {
    const OTHER = "shared-notes";
    const KEY = "notes/deploy-window";
    const THREAD = "t-42";
    const TITLE = "Deploy window chat";
    const writer = { agent: "notes-bot", user_id: "u-1", session_id: "s-1" };
    const mine = (namespace: string, role: string) => ({
      namespace,
      role,
      status: "active",
      visibility: "private",
      kind: "memory",
      description: "",
      joined_at: "2026-01-01T00:00:00Z",
      is_new: false,
    });
    await installApi(page, {
      memoryRows: 3,
      claims: [NAMESPACE, OTHER],
      mine: [mine(NAMESPACE, "admin"), mine(OTHER, "writer")],
    });
    await page.route("**/v1/memory.search", (route) =>
      route.fulfill({
        json: {
          embedding_model: "e2e",
          results: [
            {
              ...writer,
              memory_key: KEY,
              memory_type: "semantic",
              namespace: OTHER,
              version_text: "1",
              content_excerpt: "The deploy window is Tuesday at ten.",
              distance: 0.3,
              similarity: 0.72,
              rank_score: 0.81,
              confidence: 1,
            },
          ],
        },
      }),
    );
    // The hit's row is read in its own namespace; no row of the page's holds the typed text.
    await page.route("**/v1/memory.list", (route) => {
      const body = route.request().postDataJSON() as { namespace?: string; contains?: string };
      if (body.namespace === OTHER)
        return route.fulfill({
          json: {
            entries: [
              {
                ...writer,
                memory_id: "00000000-0000-0000-0002-000000000000",
                memory_key: KEY,
                memory_type: "semantic",
                confidence: 1,
                version: 1,
                version_text: "1",
                created_at: "2026-09-19T00:00:00Z",
                expires_at: null,
                pinned: false,
                tags: [],
                namespace: OTHER,
                org: "acme",
                verification: "none",
                verified_by: null,
                value: "The deploy window is Tuesday at ten.",
              },
            ],
            total: 1,
            today: 0,
            truncated: false,
            namespace_version: "1",
          },
        });
      if (body.contains) return route.fulfill({ json: { entries: [], total: 0, today: 0, truncated: false } });
      return route.fallback();
    });
    const reads: { op: string; namespace: string }[] = [];
    const read = (op: string, body: { namespace?: string }) => reads.push({ op, namespace: body.namespace ?? "" });
    await page.route("**/v1/memory.get", (route) => {
      const body = route.request().postDataJSON() as { namespace?: string; memory_key: string };
      read("memory.get", body);
      return route.fulfill({
        json: {
          ...writer,
          found: true,
          memory_key: body.memory_key,
          value: "The deploy window is Tuesday at ten.",
          memory_type: "semantic",
          confidence: 1,
          version: 1,
          pinned: false,
          tags: [],
          created_at: "2026-09-19T00:00:00Z",
          updated_at: "2026-09-19T00:00:00Z",
          status: "active",
          entities: [],
          recall_count: 0,
          last_recalled_at: null,
        },
      });
    });
    await page.route("**/v1/memory.provenance", (route) =>
      route.fulfill({
        json: {
          found: true,
          source_kind: "conversation",
          thread_exists: true,
          thread_id: THREAD,
          thread_title: TITLE,
          agent: writer.agent,
          links: [],
        },
      }),
    );
    await page.route("**/v1/conversation.get", (route) => {
      read("conversation.get", route.request().postDataJSON() as { namespace?: string });
      return route.fulfill({
        json: {
          found: true,
          thread_id: THREAD,
          title: TITLE,
          agent: writer.agent,
          msg_count: 1,
          created_at: null,
          updated_at: null,
          messages: [
            {
              msg_id: "m1",
              agent: writer.agent,
              role: "user",
              content: "When is the deploy window?",
              ts: "2026-09-18T09:00:00Z",
            },
          ],
          next_cursor: null,
        },
      });
    });

    if (from === "Memories") {
      await page.goto("/memories", { waitUntil: "domcontentloaded" });
      await page.getByRole("textbox", { name: "Search memories" }).fill("deploy window");
      await page.locator(`main [data-memory-key="${KEY}"]`).getByRole("button", { name: KEY }).click();
    } else {
      await page.goto("/conversations", { waitUntil: "domcontentloaded" });
      await page.getByRole("combobox", { name: "Search Loom" }).fill("deploy window");
      await page
        .locator("[data-header-search-panel]")
        .getByRole("option", { name: new RegExp(KEY) })
        .click();
    }
    const drawer = page.getByRole("dialog", { name: KEY });
    await expect(drawer.getByText("The deploy window is Tuesday at ten.")).toBeVisible();
    await drawer.getByRole("button", { name: /Provenance/ }).click();
    await drawer.getByRole("button", { name: TITLE }).click();
    const thread = page.getByRole("dialog", { name: TITLE });
    await expect(thread.getByText("When is the deploy window?")).toBeVisible();
    await thread.getByRole("link", { name: "Open in Conversations" }).click();

    // The entry names the thread and its namespace; the header still names the page's own
    // (found by its label: the replay is modal, so the header is out of the accessibility tree).
    const there = new RegExp(`/conversations\\?namespace=${OTHER}&thread=${THREAD}$`);
    const picker = page.locator(`header [aria-label="Namespace: ${NAMESPACE}"]`);
    await expect(page).toHaveURL(there);
    await expect(thread.getByText("When is the deploy window?")).toBeVisible();
    await expect(thread.getByText(`namespace ${OTHER}`)).toBeVisible();
    await expect(picker).toHaveCount(1);

    await page.goBack();
    await expect(page).toHaveURL(
      new RegExp(
        from === "Memories" ? `/memories\\?namespace=${NAMESPACE}&` : `/conversations\\?namespace=${NAMESPACE}$`,
      ),
    );
    await expect(drawer.getByText("The deploy window is Tuesday at ten.")).toBeVisible();
    await expect(thread).toBeHidden();

    const before = reads.length;
    await page.goForward();
    await expect(page).toHaveURL(there);
    await expect(thread.getByText("When is the deploy window?")).toBeVisible();
    await expect(thread.getByText(`namespace ${OTHER}`)).toBeVisible();
    await expect(drawer).toBeHidden();
    await expect(picker).toHaveCount(1);
    expect(reads.slice(before)).toEqual([{ op: "conversation.get", namespace: OTHER }]);
    // Every read of the memory and of its conversation asked the namespace the hit came from.
    expect(reads.filter((r) => r.namespace !== OTHER)).toEqual([]);
  });
}

const sectionLink = (page: Page, name: RegExp) =>
  page.getByRole("navigation", { name: "Sections" }).getByRole("link", { name });

test("a sidebar jump focuses the new page's h1 and says where it went", async ({ page }) => {
  await installApi(page, { memoryRows: 3, knowledgeRows: 2 });
  await page.goto("/memories", { waitUntil: "domcontentloaded" });
  await expect(page.locator("[data-memory-open]").first()).toBeVisible();
  await sectionLink(page, /^Documents/).click();
  await expect(page).toHaveURL(new RegExp(`/documents\\?namespace=${NAMESPACE}$`));
  await expect(page.getByRole("heading", { level: 1, name: "Documents" })).toBeFocused();
  await expect(page.locator("#loom-nav-status")).toHaveText("Documents");
  // The tab names the place shown too.
  await expect(page).toHaveTitle(`Namespace ${NAMESPACE} · Documents · Loom`);
  // Back is not a new navigation: the Memories h1 takes the focus, the list at its top.
  await page.goBack();
  await expect(page.getByRole("heading", { level: 1, name: "Memories" })).toBeFocused();
});

// Every row list keys its rows (data-focus-key), so Back focuses the row that had it. The
// link is clicked from script, which leaves the focus on the row as the jump is made.
test("Back after a jump focuses the Library row that had the focus", async ({ page }) => {
  await installApi(page, { memoryRows: 3, knowledgeRows: 5 });
  await page.goto("/documents", { waitUntil: "domcontentloaded" });
  const open = page.locator("[data-doc-row]").nth(2).locator("[data-row-open]");
  await expect(open).toBeVisible();
  await open.focus();
  await sectionLink(page, /^Memories/).evaluate((a) => (a as HTMLElement).click());
  await expect(page).toHaveURL(new RegExp(`/memories\\?namespace=${NAMESPACE}$`));
  await page.goBack();
  await expect(page.locator("[data-doc-row]").nth(2).locator("[data-row-open]")).toBeFocused();
});
