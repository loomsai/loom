import { expect, test, type Locator, type Page } from "@playwright/test";
import * as fs from "node:fs";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { violations } from "./axe";
import {
  boxOf,
  CODE_REPO,
  codeReposFixture,
  installApi,
  knowledgeSourcesFixture,
  NAMESPACE,
  sourceRateFixture,
  trackerSourcesFixture,
  TRACKER_PRIVATE_NS,
  TRACKER_PUBLIC_NS,
  MIN_TARGET_PX,
  type TrackerSourceFixture,
} from "./fixtures";

// A repository is one list row with two facets: `code.repos` and `tracker.source.list`
// join by repository into one row; line 1 is the name and the worst branch's health,
// line 2 a muted summary, and the one inline action a split button (Open / Join /
// Request access, its menu naming the branches). Opened, the row shows a table of its
// branches (a menu per branch), the tracker line with the scope chips, and a folded
// Settings for maintainers. Five verbs on both facets; the page lives at /repositories;
// at 400 px nothing truncates and every control is 44 px under a coarse pointer.

const SHOTS = path.resolve(fileURLToPath(new URL(".", import.meta.url)), "../e2e-screenshots");

async function shot(page: Page, name: string): Promise<void> {
  fs.mkdirSync(SHOTS, { recursive: true });
  const file = path.join(SHOTS, `${name}.png`);
  await page.screenshot({ path: file, fullPage: true });
  await test.info().attach(name, { path: file, contentType: "image/png" });
}

function collectErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  return errors;
}

/** A `namespace.join` body asking for the viewer role, as the fixture records it. */
const joinCall = (namespace: string) => ({ op: "join", org: "dev", namespace, role: "viewer", consumer: "loom-ui" });

const card = (page: Page) => page.getByRole("region", { name: CODE_REPO, exact: true });

/** Opens a folded card by its heading and waits for the facets. */
async function unfold(region: Locator, repo: string): Promise<void> {
  const toggle = region.getByRole("button", { name: repo, exact: true });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
}

/** The repository's branches for a member with `role`, their docs on the trunk's namespace. */
const reposWith = (role: "viewer" | "admin") =>
  codeReposFixture().map((r) => ({
    ...r,
    my_status: "member" as const,
    my_role: role,
    docs_namespace: "code-clickhouse",
  }));

async function noOverflow(el: Locator): Promise<void> {
  const box = await el.evaluate((n) => ({ sw: n.scrollWidth, cw: n.clientWidth }));
  expect(box.sw, `scrollWidth ${box.sw} > clientWidth ${box.cw}`).toBeLessThanOrEqual(box.cw);
}

test.describe("desktop 1360", () => {
  test.use({ viewport: { width: 1360, height: 900 } });

  test("one row for ClickHouse/ClickHouse with both facets; five verbs; joins call namespace.join once each; diagnostics only for a maintainer", async ({
    page,
  }) => {
    const calls = await installApi(page, { codeRepos: codeReposFixture(), trackerSources: trackerSourcesFixture() });
    const errors = collectErrors(page);
    await page.goto("/repositories");
    await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`/repositories\\?namespace=${NAMESPACE}$`));
    // No "tracker sources" heading; the plane is named by its contents.
    await expect(page.getByRole("heading", { name: "tracker sources" })).toHaveCount(0);
    await expect(page.getByRole("region", { name: /^tracker source/ })).toHaveCount(0);
    // The toolbar: the filter leads, the count at its end.
    const bar = page.getByRole("search", { name: "Search and filters" });
    await expect(bar.getByRole("textbox", { name: "Filter repositories" })).toBeVisible();
    await expect(bar.getByText("3 repositories · 3 branches")).toBeVisible();

    const c = card(page);
    await expect(c).toHaveCount(1);
    await expect(c.getByRole("heading", { level: 2, name: CODE_REPO })).toBeVisible();
    // Folded: health, the summary and the one inline action; no branch table yet.
    await expect(c.getByText("Up to date", { exact: true })).toBeVisible();
    await expect(c.getByText("open", { exact: true })).toHaveCount(0);
    await expect(c.getByText("3 branches · 31,539 files · indexed 2h ago · not joined")).toBeVisible();
    await expect(c.getByRole("button", { name: "Join", exact: true })).toBeVisible();
    await expect(c.getByRole("table")).toHaveCount(0);
    await shot(page, "14-repositories-desktop-folded");
    await unfold(c, CODE_REPO);
    const table = c.getByRole("table", { name: `${CODE_REPO} branches` });
    await expect(table.getByRole("row")).toHaveCount(4);
    await expect(table.getByRole("row", { name: /master/ })).toContainText("31,539");
    await expect(table.getByRole("row", { name: /master/ })).toContainText("412,000");
    const rec = c.getByRole("group", { name: "Tracker" });
    await expect(rec.getByText("22,579 issues · 65,328 PRs")).toBeVisible();
    await expect(rec.getByText(/refreshed/)).toBeVisible();
    await expect(rec.getByRole("button", { name: "Public: not joined, join" })).toBeVisible();
    // The fixture's private namespace declares ClickHouse/example-private only, so its
    // chip sits on that record-only row, not here.
    await expect(rec.getByRole("button", { name: /Private/ })).toHaveCount(0);
    // Diagnostics are not on a reader's row; no slug or branch in any button label.
    await expect(c.getByText("qa.example:9440")).toHaveCount(0);
    await expect(c.getByText(/contract/)).toHaveCount(0);
    await expect(c.getByText("Settings")).toHaveCount(0);
    await expect(c.getByRole("button", { name: /tracker-clickhouse/ })).toHaveCount(0);
    await expect(c.getByRole("button", { name: /· master|· 25\.8/ })).toHaveCount(0);
    // The private namespace declares ClickHouse/example-private, and clickstack names
    // ClickHouse/clickstack: each gets a record-only row headed by that repository.
    const priv = page.getByRole("region", { name: "ClickHouse/example-private", exact: true });
    await expect(priv).toBeVisible();
    await expect(priv.getByText("Restricted", { exact: true })).toBeVisible();
    await expect(priv.getByRole("button", { name: "Request access", exact: true })).toBeVisible();
    await unfold(priv, "ClickHouse/example-private");
    await expect(priv.getByRole("table")).toHaveCount(0);
    const privRec = priv.getByRole("group", { name: "Tracker" });
    await expect(
      privRec.getByRole("button", { name: "Private (restricted): not joined, request access" }),
    ).toBeVisible();
    const cs = page.getByRole("region", { name: "ClickHouse/clickstack", exact: true });
    await expect(cs.getByText("tracker: no credential · not joined")).toBeVisible();
    await unfold(cs, "ClickHouse/clickstack");
    await expect(cs.getByText("No credential", { exact: true })).toBeVisible();
    await expect(cs.getByText("Public · registering…")).toBeVisible();
    await expect(cs.getByRole("button", { name: /^Join/ })).toHaveCount(0);
    expect(calls.trackerSources).toBe(1);
    expect(calls.join).toEqual([]);
    await shot(page, "15-repositories-desktop-before-join");

    // The row's Join joins the open trunk directly — one namespace.join.
    await c.getByRole("button", { name: "Join", exact: true }).click();
    await expect(table.getByRole("row", { name: /master/ })).toContainText("Reading");
    expect(calls.join).toEqual(["code-clickhouse"].map(joinCall));
    await expect(c.getByRole("button", { name: "Open", exact: true })).toBeVisible();
    await expect(c.getByText("3 branches · 31,539 files · indexed 2h ago · you read 1 of 3")).toBeVisible();

    // The tracker line: the Public chip confirms, then one namespace.join with the tracker namespace.
    await rec.getByRole("button", { name: "Public: not joined, join" }).click();
    let dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Join the tracker?")).toBeVisible();
    await dialog.getByRole("button", { name: "Join", exact: true }).click();
    await expect(rec.getByRole("button", { name: "Public: reading" })).toBeVisible();
    expect(calls.join).toEqual(["code-clickhouse", TRACKER_PUBLIC_NS].map(joinCall));
    await expect(page.locator("[data-toast-viewport]")).toContainText(
      `Joined ${TRACKER_PUBLIC_NS} (${CODE_REPO}) · read-only`,
    );
    await expect(rec.getByRole("button", { name: "Leave · tracker" })).toBeVisible();

    // Request access on the restricted record facet (the record-only row).
    await privRec.getByRole("button", { name: "Private (restricted): not joined, request access" }).click();
    dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Request access to the tracker?")).toBeVisible();
    await expect(dialog.getByText(/Private tracker\./)).toBeVisible();
    await dialog.getByRole("button", { name: "Request access" }).click();
    await expect(privRec.getByRole("button", { name: "Private (restricted): requested" })).toBeVisible();
    await expect(priv.getByText("Requested", { exact: true })).toBeVisible();
    expect(calls.join).toEqual(["code-clickhouse", TRACKER_PUBLIC_NS, TRACKER_PRIVATE_NS].map(joinCall));
    await expect(page.locator("[data-toast-viewport]")).toContainText("Access requested");

    // Request access on the restricted branch from its row's menu: the request dialog with its role choice.
    await table.getByRole("button", { name: `Actions for ${CODE_REPO} @ 25.7` }).click();
    await page.getByRole("menuitem", { name: "Request access" }).click();
    dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("radio", { name: /Reader/ })).toBeChecked();
    await expect(dialog.getByRole("radio", { name: /Maintainer/ })).toBeVisible();
    await dialog.getByRole("button", { name: "Request access" }).click();
    await expect(table.getByRole("row", { name: /25\.7/ })).toContainText("Requested");
    expect(calls.join).toEqual(
      ["code-clickhouse", TRACKER_PUBLIC_NS, TRACKER_PRIVATE_NS, "code-clickhouse-25-7"].map(joinCall),
    );
    // A request waiting on a maintainer is information, not a warning.
    await expect(page.getByText("Waiting for a maintainer.")).toBeVisible();
    // The repository's verbs sit in the split button's menu.
    await c.getByRole("button", { name: `More actions for ${CODE_REPO}` }).click();
    await expect(page.getByRole("menuitem", { name: "Choose branches…" })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Open master" })).toBeVisible();
    await expect(page.getByRole("menuitem", { name: "Request maintainer access" })).toHaveCount(0); // a request is pending
    await page.keyboard.press("Escape");
    await shot(page, "16-repositories-desktop-joined-requested");

    // Open the record: the picker on the tracker namespace, the Graph view in Patterns mode.
    await rec.getByRole("button", { name: "Public: reading" }).click();
    await expect(page).toHaveURL(new RegExp(`/graph\\?namespace=${TRACKER_PUBLIC_NS}&mode=patterns$`));
    await expect(page.getByRole("button", { name: `Namespace: ${TRACKER_PUBLIC_NS}` })).toBeVisible();
    await expect(page.getByRole("button", { name: "Patterns" })).toHaveAttribute("aria-pressed", "true");
    expect(errors).toEqual([]);
  });

  test("a failed read says so with Retry, and Retry reads again", async ({ page }) => {
    await installApi(page, { codeRepos: codeReposFixture() });
    let fail = true;
    await page.route("**/v1/code.repos", (r) =>
      fail
        ? r.fulfill({
            status: 503,
            contentType: "application/json",
            body: JSON.stringify({ detail: { code: "INTERNAL", message: "ClickHouse timed out" } }),
          })
        : r.fallback(),
    );
    await page.goto("/repositories");
    await expect(page.getByRole("heading", { name: "Couldn't load repositories" })).toBeVisible();
    await expect(page.getByText("No repositories yet")).toHaveCount(0);
    fail = false;
    await page.getByRole("button", { name: "Retry" }).click();
    await expect(card(page)).toBeVisible();
  });

  test("nothing indexed: the onboarding steps and one Add repository", async ({ page }) => {
    await installApi(page, { codeRepos: [] });
    await page.goto("/repositories");
    await expect(page.getByRole("heading", { name: "Index your first repository" })).toBeVisible();
    await expect(page.getByText("Add a Git remote and a branch")).toBeVisible();
    await expect(page.getByText("Loom indexes it in the background")).toBeVisible();
    await expect(page.getByText("Agents search it", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Add repository" })).toHaveCount(1);
  });

  test("the sidebar link says Repositories and points to /repositories", async ({ page }) => {
    await installApi(page, { codeRepos: codeReposFixture() });
    await page.goto("/repositories?repo=");
    await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
    await expect(page).toHaveURL(/\/repositories/);
    const link = page.getByRole("link", { name: "Repositories" }).first();
    await expect(link).toHaveAttribute("href", "/repositories");
  });

  test("a server without tracker.source.list: the rows render, the tracker line says so, no error banner", async ({
    page,
  }) => {
    const calls = await installApi(page, { codeRepos: codeReposFixture() });
    await page.goto("/repositories");
    await expect(card(page)).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
    await unfold(card(page), CODE_REPO);
    await expect(card(page).getByRole("table", { name: `${CODE_REPO} branches` })).toBeVisible();
    await expect(card(page).getByRole("group", { name: "Tracker" })).toContainText(
      "Trackers are not available on this deployment yet.",
    );
    await expect(page.getByText("Trackers are not available on this deployment yet.")).toHaveCount(1);
    await page.waitForTimeout(300);
    expect(calls.trackerSources).toBe(1);
  });

  test("a viewer token issues no request its role cannot make", async ({ page }) => {
    const calls = await installApi(page, {
      codeRepos: codeReposFixture(),
      trackerSources: trackerSourcesFixture(),
      viewer: true,
    });
    const requested: string[] = [];
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (u.pathname.startsWith("/v1/")) requested.push(u.pathname);
    });
    await page.goto("/repositories");
    await expect(card(page)).toBeVisible();
    await page.waitForTimeout(600);
    const unexpected = requested.filter((p) =>
      /^\/v1\/(qa\.source\.(add|check|rotate|remove)|knowledge\.source\.(add|check|rotate|remove|sync_now)|admin\/|namespace\.(join|leave|cancel_request))/.test(
        p,
      ),
    );
    expect(unexpected).toEqual([]);
    expect(calls.join).toEqual([]);
    expect(calls.trackerSources).toBe(1);
    // Check now is a viewer read and stays; the admin verbs are not offered.
    await expect(page.getByRole("button", { name: /rotate|retire|remove/i })).toHaveCount(0);
    await expect(page.locator("#main").getByText("Settings", { exact: true })).toHaveCount(0);
  });
});

// The Sources facet: an opened card reads `knowledge.source.list` once for the trunk's
// docs namespace (a folded card reads nothing); a reader sees each source's last sync and
// no verb, the namespace's admin gets the verbs, each a dialog loaded on first use.
test.describe("document sources", () => {
  test("a reader sees each source's last sync and no mutation, read once when the card opens", async ({ page }) => {
    const calls = await installApi(page, {
      codeRepos: reposWith("viewer"),
      knowledgeSources: knowledgeSourcesFixture(),
      viewer: true,
    });
    const requested: string[] = [];
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (u.pathname.startsWith("/v1/knowledge.source.")) requested.push(u.pathname);
    });
    await page.goto("/repositories");
    await expect(card(page)).toBeVisible();
    await page.waitForTimeout(300);
    expect(calls.knowledgeSources).toBe(0);
    await unfold(card(page), CODE_REPO);
    const sources = card(page).getByRole("group", { name: "Sources" });
    await expect(sources).toContainText("design-docs");
    await expect(sources).toContainText("Synced");
    await expect(sources).toContainText("12 documents listed · 3 written · 1 not converted");
    await expect(sources.getByRole("button")).toHaveText(["design-docs", "Refresh sources"]);
    await expect(sources.getByRole("button", { name: "Add a source" })).toHaveCount(0);
    await expect(sources.getByRole("button", { name: "Actions for design-docs" })).toHaveCount(0);
    // The upstream budget is a namespace admin's to read: no Rate column for a reader.
    await expect(sources.getByText("Rate", { exact: true })).toHaveCount(0);
    await page.waitForTimeout(300);
    expect(requested).toEqual(["/v1/knowledge.source.list"]);
    expect(calls.knowledgeSources).toBe(1);
  });

  test("a server without the op says so in the facet, no error banner", async ({ page }) => {
    await installApi(page, { codeRepos: reposWith("viewer"), knowledgeSources: "absent" });
    await page.goto("/repositories");
    await unfold(card(page), CODE_REPO);
    await expect(card(page).getByRole("group", { name: "Sources" })).toContainText(
      "Document sources are not available on this deployment yet.",
    );
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("the namespace's admin reads each source's upstream budget in the Rate column", async ({ page }) => {
    const [running] = knowledgeSourcesFixture();
    const until = "2026-10-02T00:02:00+00:00";
    const paused = {
      ...running,
      name: "slow-docs",
      rate: sourceRateFixture({ state: "paused", declared_rps: 0.5, rate_rps: 0.5, paused_until: until }),
    };
    await installApi(page, { codeRepos: reposWith("admin"), knowledgeSources: [running, paused] });
    await page.goto("/repositories");
    await unfold(card(page), CODE_REPO);
    const sources = card(page).getByRole("group", { name: "Sources" });
    await expect(sources.getByText("Rate", { exact: true })).toHaveCount(2);
    await expect(sources.getByText("3 req/s", { exact: true })).toBeVisible();
    await expect(sources.getByText(/^Paused until/)).toBeVisible();
  });

  test("the namespace's admin gets Add a source, off until a check, and each verb's dialog", async ({ page }) => {
    const errors = collectErrors(page);
    await installApi(page, { codeRepos: reposWith("admin"), knowledgeSources: knowledgeSourcesFixture() });
    await page.goto("/repositories");
    await unfold(card(page), CODE_REPO);
    const sources = card(page).getByRole("group", { name: "Sources" });
    await sources.getByRole("button", { name: "Add a source" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("button", { name: "Add source" })).toBeDisabled();
    await expect(dialog.getByRole("radio", { name: "My connected account", exact: true })).toBeChecked();
    await expect(dialog.locator('input[type="password"]')).toHaveCount(0);
    await dialog.getByRole("radio", { name: "Shared credential", exact: true }).click();
    await expect(dialog.getByLabel(/^Service account key/)).toHaveAttribute("type", "password");
    await dialog.getByRole("button", { name: "Cancel" }).click();
    for (const verb of ["Check", "Sync now", "Rotate credential", "Retire"]) {
      await sources.getByRole("button", { name: "Actions for design-docs" }).click();
      await page.getByRole("menuitem", { name: verb }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog")).toHaveCount(0);
    }
    expect(errors).toEqual([]);
  });
});

// What fills a tracker: one with no rows and no reported feed run says so in the Trackers
// list and on the card, and a maintainer's Settings show how the last feed run ended.
test.describe("what fills a tracker", () => {
  test.use({ viewport: { width: 1360, height: 900 } });

  const UNFILLED_NOTE =
    "No issue or pull request has been written to this tracker's database. Run a feed on a host to fill it.";

  /** The fixture's sources with `qa` changed and its public namespace administered. */
  const sourcesWith = (over: Partial<TrackerSourceFixture>): TrackerSourceFixture[] =>
    trackerSourcesFixture().map((s) =>
      s.name === "qa"
        ? {
            ...s,
            ...over,
            namespaces: s.namespaces.map((n) =>
              n.namespace === TRACKER_PUBLIC_NS ? { ...n, member_role: "admin" } : n,
            ),
          }
        : s,
    );

  /** Opens the card and its Settings, and answers the tracker's details group. */
  async function settingsOf(page: Page): Promise<Locator> {
    await unfold(card(page), CODE_REPO);
    await card(page).getByRole("button", { name: "Settings" }).click();
    const details = card(page).getByRole("group", { name: "Tracker qa" });
    await expect(details).toBeVisible();
    return details;
  }

  test("a tracker nothing fills says so in the Trackers list, on the card and in Settings", async ({ page }) => {
    const errors = collectErrors(page);
    await installApi(page, {
      codeRepos: codeReposFixture(),
      trackerSources: sourcesWith({ freshness: { issues: 0, prs: 0, last_refresh_at: "" }, feed: null }),
    });
    await page.goto("/repositories");
    const row = page
      .getByRole("list", { name: "Trackers" })
      .getByRole("listitem")
      .filter({ hasText: "qa_intelligence" });
    await expect(row.getByText("Nothing fills it yet")).toBeVisible();
    await expect(row.getByText(UNFILLED_NOTE)).toBeVisible();
    await expect(row.getByText("0 issues · 0 PRs")).toBeVisible();

    const details = await settingsOf(page);
    // A maintainer's card also holds the group "Tracker qa".
    const rec = card(page).getByRole("group", { name: "Tracker", exact: true });
    await expect(rec.getByText("Nothing fills it yet")).toBeVisible();
    await expect(rec.getByText(UNFILLED_NOTE)).toBeVisible();
    await expect(details.getByText("Filled by")).toBeVisible();
    await expect(details.getByText("Not reported")).toBeVisible();
    await expect(details.getByText("Last filled")).toHaveCount(0);
    await expect(details.getByText("Last feed error")).toHaveCount(0);
    expect(await violations(page)).toEqual([]);
    expect(errors).toEqual([]);
  });

  test("a tracker whose last feed run failed says why in Settings", async ({ page }) => {
    const errors = collectErrors(page);
    await installApi(page, {
      codeRepos: codeReposFixture(),
      trackerSources: sourcesWith({
        feed: { provider: "github", last_run_at: "2026-09-16T17:20:00+00:00", ok: false, error: "credential" },
      }),
    });
    await page.goto("/repositories");
    await expect(page.getByRole("list", { name: "Trackers" })).toBeVisible();
    const details = await settingsOf(page);
    // The tracker holds rows: a failed run is a maintainer's detail, not a warning.
    await expect(page.getByText("Nothing fills it yet")).toHaveCount(0);
    await expect(details.getByText("Filled by")).toBeVisible();
    await expect(details.getByText("GitHub", { exact: true })).toBeVisible();
    await expect(details.getByText("Last feed error")).toBeVisible();
    await expect(
      details.getByText("The provider refused the feed's credential. Give the feed a valid token or key."),
    ).toBeVisible();
    await expect(details.getByRole("time")).toBeVisible();
    await expect(details.getByText("Last filled")).toHaveCount(0);
    expect(await violations(page)).toEqual([]);
    expect(errors).toEqual([]);
  });
});

// The Docs facet of an opened card: the repository's Markdown files as documents. The row
// the page's read brings carries the option, a maintainer turns it off through the
// confirm, and a stored save leaves the focus on the switch.
test.describe("Markdown files as documents", () => {
  test.use({ viewport: { width: 1360, height: 900 } });

  const OPTION = { paths: ["docs/**/*.md"], link_template: "https://example.com/blob/{commit}/{path}" };

  test("a maintainer sees the option, turns it off through the confirm, and the focus lands on the switch", async ({
    page,
  }) => {
    const errors = collectErrors(page);
    const rows = reposWith("admin").map((r) => ({
      ...r,
      documents: {
        enabled: true,
        ...OPTION,
        namespace: "code-clickhouse",
        count: 1234,
        head: "0123456789abcdef0123456789abcdef01234567",
        left_out: 0,
      },
    }));
    await installApi(page, { codeRepos: rows });
    const saves: unknown[] = [];
    await page.route("**/v1/code.repo.set_documents", async (route) => {
      saves.push(route.request().postDataJSON());
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ org: "dev", namespace: "code-clickhouse", enabled: false, ...OPTION }),
      });
    });

    await page.goto("/repositories");
    await unfold(card(page), CODE_REPO);
    const section = card(page).getByRole("region", { name: "Markdown files as documents" });
    await expect(section).toBeVisible();
    const toggle = section.getByRole("switch", { name: "Markdown files as documents" });
    await expect(toggle).toBeChecked();
    await expect(section).toContainText("1,234 files are documents, at commit 0123456789ab");
    const documents = card(page).getByRole("region", { name: "Documents", exact: true });
    await expect(documents).toBeVisible();
    expect(await violations(page)).toEqual([]);

    // Declined: nothing is sent, and the focus is back on the button that asked.
    await toggle.click();
    const save = section.getByRole("button", { name: "Save" });
    await save.click();
    const dialog = page.getByRole("dialog", { name: `Turn off Markdown files as documents for ${CODE_REPO}?` });
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(dialog).toHaveCount(0);
    expect(saves).toEqual([]);
    await expect(save).toBeFocused();

    // Confirmed: one call with the stored paths and template. Save is disabled on the
    // clean form the answer leaves, so the focus goes to the switch.
    await save.click();
    await dialog.getByRole("button", { name: "Turn off" }).click();
    await expect(
      page.getByText(`The next ingest pass of ${CODE_REPO} removes the documents made from its files`),
    ).toBeVisible();
    expect(saves).toHaveLength(1);
    expect(saves[0]).toMatchObject({ org: "dev", namespace: "code-clickhouse", enabled: false, ...OPTION });
    await expect(toggle).not.toBeChecked();
    await expect(toggle).toBeFocused();
    await expect(documents).toHaveCount(0);
    expect(await violations(page)).toEqual([]);
    expect(errors).toEqual([]);
  });
});

test.describe("phone 400, coarse pointer", () => {
  test.use({ viewport: { width: 400, height: 860 }, hasTouch: true, isMobile: true });

  test("nothing truncates: the row and its title fit, the split button takes the width under the summary, every control is 44 px", async ({
    page,
  }) => {
    await installApi(page, { codeRepos: codeReposFixture(), trackerSources: trackerSourcesFixture() });
    const errors = collectErrors(page);
    await page.goto("/repositories");
    const c = card(page);
    await expect(c).toBeVisible();
    const title = c.getByRole("heading", { level: 2, name: CODE_REPO });
    await expect(title).toHaveText(CODE_REPO);
    await noOverflow(title);
    await noOverflow(c);
    // The page itself does not scroll sideways.
    const doc = await page.evaluate(() => ({
      sw: document.documentElement.scrollWidth,
      cw: document.documentElement.clientWidth,
    }));
    expect(doc.sw).toBeLessThanOrEqual(doc.cw);
    // The action sits under the summary line and takes the row's width.
    const summary = c.getByText("3 branches · 31,539 files · indexed 2h ago · not joined");
    const sb = await boxOf(summary);
    const join = c.getByRole("button", { name: "Join", exact: true });
    const jb = await boxOf(join);
    expect(jb.y).toBeGreaterThan(sb.y + sb.height - 1);
    const more = await boxOf(c.getByRole("button", { name: `More actions for ${CODE_REPO}` }));
    const row = await boxOf(c.locator(".list-row"));
    expect(more.x + more.width - jb.x).toBeGreaterThan(row.width - 40);
    // Folded, the row is short, and the disclosure itself is a 44 px target.
    expect(row.height).toBeLessThan(200);
    const toggle = c.getByRole("button", { name: CODE_REPO, exact: true });
    expect((await boxOf(toggle)).height).toBeGreaterThanOrEqual(MIN_TARGET_PX);
    await shot(page, "17-repositories-phone-folded");
    await unfold(c, CODE_REPO);
    await noOverflow(c);
    // The branch table stacks: each branch is a card of Branch · Health · Last indexed.
    const table = c.getByRole("table", { name: `${CODE_REPO} branches` });
    await expect(table.getByRole("row", { name: /master/ }).getByText("Up to date")).toBeVisible();
    await expect(table.getByRole("row", { name: /master/ }).getByText("31,539")).toBeHidden();
    // Every control on the row is a 44 px target under a coarse pointer.
    const buttons = c.getByRole("button");
    const n = await buttons.count();
    expect(n).toBeGreaterThanOrEqual(6);
    for (let i = 0; i < n; i++) {
      const b = buttons.nth(i);
      if (!(await b.isVisible())) continue;
      const box = await boxOf(b);
      const name = (await b.getAttribute("aria-label")) ?? (await b.innerText());
      expect(box.height, `${name} height`).toBeGreaterThanOrEqual(MIN_TARGET_PX);
      expect(box.width, `${name} width`).toBeGreaterThanOrEqual(MIN_TARGET_PX);
    }
    await expect(c.getByText("Up to date", { exact: true }).first()).toBeVisible();
    await shot(page, "17-repositories-phone");
    expect(errors).toEqual([]);
  });
});

// Add repository on a remote with more branches than one page: a text the page cannot
// answer offers Search the remote. At 375 px the search row wraps (the field keeps the
// whole width, the count and the button under it) and the dialog never scrolls sideways.
async function openSearchRemote(page: Page): Promise<Locator> {
  await installApi(page, { codeRepos: codeReposFixture() });
  const branches = Array.from({ length: 30 }, (_, i) => ({ name: `26.${i}`, sha: `s${i}` }));
  await page.route("**/v1/code.repo.remote_branches", (r) =>
    r.fulfill({
      json: {
        org: "dev",
        repo: "acme/widgets",
        remote: "https://github.com/acme/widgets.git",
        provider: "github",
        warnings: [],
        default_branch: "26.0",
        branches,
        suggested: [],
        indexed: [],
        cap: 5,
        total: 15898,
        matched: 15898,
        truncated: true,
        query: "",
      },
    }),
  );
  await page.goto("/repositories");
  await page.getByRole("button", { name: "Add repository" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Repository").fill("acme/widgets");
  await dialog.getByRole("button", { name: "Find branches" }).click();
  await dialog.getByLabel("Search branches").fill("release-24");
  return dialog;
}

for (const width of [375, 1440]) {
  test.describe(`${width} px, Add repository with a long branch list`, () => {
    test.use({ viewport: { width, height: 900 } });
    test("a text the page misses shows Search the remote, and nothing overflows", async ({ page }) => {
      const errors = collectErrors(page);
      const dialog = await openSearchRemote(page);
      const button = dialog.getByRole("button", { name: "Search the remote" });
      await expect(button).toBeVisible();
      await noOverflow(dialog);
      const field = await boxOf(dialog.getByLabel("Search branches"));
      const content = await boxOf(dialog.getByRole("list", { name: "Branches" }));
      const box = await boxOf(dialog);
      // The input keeps most of the content's width (a whole row of its own at 375 px); the
      // button sits inside the dialog.
      expect(field.width).toBeGreaterThan(content.width * (width < 640 ? 0.6 : 0.4));
      const b = await boxOf(button);
      expect(b.x + b.width).toBeLessThanOrEqual(box.x + box.width + 1);
      const doc = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(doc).toBeLessThanOrEqual(0);
      expect(errors).toEqual([]);
    });
  });
}
