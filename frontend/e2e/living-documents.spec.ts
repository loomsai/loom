import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE } from "./fixtures";

// The Library's stale sections: the Possibly stale filter lists a marked document, its
// preview opens on its text with the jump list and the first callout shown without
// expanding anything, each callout stands above its section, and Still accurate sends the
// person's note. A caller who cannot read the change gets the server's note in its place.

const COMMIT = "0123456789abcdef0123456789abcdef01234567";
const URI = "docs/setup.md";
const TEXT = ["# Setup", "Intro.", "## Install", "Run the installer.", "## Config", "Edit config.yaml."].join("\n");
const NOTE = "parse_config changed in src/config.py; fix the text in docs/setup.md.";
const CANNOT_CHECK = "The change is in a repository you cannot read. Ask a steward who can read it.";

const mark = (readable: boolean) => ({
  mark_id: "m-cfg",
  cause: "code",
  section: "Setup > Config",
  state: "open",
  demotes: true,
  sorts_last: false,
  repos: readable ? ["r-1"] : [],
  change_readable: readable,
  ...(readable ? { first_commit: COMMIT, latest_commit: COMMIT, latest_commit_author: "dana" } : {}),
  since: "2026-12-01T10:00:00Z",
  changed_at: "2026-12-02T10:00:00Z",
  parts: [
    {
      key: "p-1",
      kind: "symbol",
      channel: "frontmatter",
      declared: "parse_config",
      declared_in: "covers",
      state: "changed",
      change_kind: "body",
      opened_at: "2026-12-01T10:00:00Z",
    },
  ],
  note: NOTE,
  trust: "possibly_stale",
  ...(readable ? {} : { cannot_check_note: CANNOT_CHECK }),
  line: 5,
});

const row = (readable: boolean) => ({
  source_uri: URI,
  title: "Setup",
  original_filename: "setup.md",
  description: "",
  tags: [],
  ingested_at: "2026-12-01T10:00:00Z",
  chunk_count: 3,
  superseded: false,
  has_blob: false,
  marks: [mark(readable)],
  tracks_code_in: ["r-1"],
});

const UNMARKED = { ...row(true), source_uri: "docs/intro.md", title: "Intro", marks: [], tracks_code_in: [] };

/** The Library over one marked document and one unmarked; the bodies of every list and
 *  confirm are recorded. */
async function library(page: Page, readable: boolean) {
  await installApi(page, {});
  const lists: Record<string, unknown>[] = [];
  const confirms: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.list", (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    lists.push(body);
    const rows = body.stale ? [row(readable)] : [row(readable), UNMARKED];
    return route.fulfill({
      json: {
        rows,
        next_cursor: null,
        checked: [{ repo: "r-1", state: "checked", note: `Loom has checked acme/api up to ${COMMIT.slice(0, 12)}` }],
      },
    });
  });
  await page.route("**/v1/knowledge.get", (route) =>
    route.fulfill({
      json: {
        found: true,
        source_uri: URI,
        title: "Setup",
        content: TEXT,
        revision: 4,
        tags: [],
        text_owner: { kind: "loom" },
        stale_sections: [mark(readable)],
      },
    }),
  );
  await page.route("**/v1/knowledge.update_metadata", (route) => {
    confirms.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({
      json: {
        outcome: "updated",
        confirm_results: [{ index: 0, section: "Setup > Config", mark_id: "m-cfg", result: "cleared" }],
      },
    });
  });
  await page.goto("/documents");
  await expect(page.getByRole("button", { name: "Preview Setup", exact: true })).toBeVisible();
  return { lists, confirms };
}

async function staleList(page: Page) {
  await page.getByRole("button", { name: "Possibly stale", exact: true }).click();
  await expect(page.getByText(`Loom has checked acme/api up to ${COMMIT.slice(0, 12)}`)).toBeVisible();
  await expect(page.getByRole("button", { name: "Preview Intro", exact: true })).toHaveCount(0);
}

test("the stale list opens a document on its callout, and Still accurate sends the note", async ({ page }) => {
  const { lists, confirms } = await library(page, true);
  await staleList(page);
  expect(lists.at(-1)).toMatchObject({ namespace: NAMESPACE, stale: true, order: "stale_since" });

  await page.getByRole("button", { name: "Preview Setup", exact: true }).click();
  const dialog = page.getByRole("dialog");
  // Shown without expanding anything: the jump list and the callout in the open text.
  const jump = dialog.getByRole("region", { name: "Possibly stale (1)" });
  await expect(jump).toBeVisible();
  const callout = dialog.getByRole("region", { name: "Setup > Config" });
  await expect(callout).toBeVisible();
  await expect(callout).toContainText(NOTE);
  // The callout stands directly above its section's first line.
  const section = dialog.locator("pre", { hasText: "## Config" });
  const [above, below] = await Promise.all([callout.boundingBox(), section.boundingBox()]);
  expect(above && below && above.y + above.height <= below.y + 1).toBe(true);
  await jump.getByRole("button", { name: /Setup > Config/ }).click();
  await expect(callout).toBeFocused();
  // The callout's badge, note and buttons hold their contrast in a real browser.
  expect(await violations(page)).toEqual([]);

  await callout.getByRole("button", { name: "Still accurate" }).click();
  const confirm = page.getByRole("dialog", { name: "Still accurate" });
  await expect(confirm).toContainText("parse_config · Changed · body change");
  await confirm.getByLabel("Why it still holds (required)").fill("Only the default changed; the text holds.");
  await confirm.getByRole("button", { name: "Still accurate" }).click();
  await expect(page.getByText("Marked as still accurate.")).toBeVisible();
  expect(confirms).toHaveLength(1);
  expect(confirms[0]).toMatchObject({
    namespace: NAMESPACE,
    source_uri: URI,
    confirm: [{ section: "Setup > Config", seen_commit: COMMIT }],
    note: "Only the default changed; the text holds.",
    client_channel: "dashboard",
    expected_revision: 4,
  });
});

test("a caller who cannot read the change gets the server's note in place of Still accurate", async ({ page }) => {
  await library(page, false);
  await staleList(page);
  await page.getByRole("button", { name: "Preview Setup", exact: true }).click();
  const callout = page.getByRole("dialog").getByRole("region", { name: "Setup > Config" });
  await expect(callout).toContainText(CANNOT_CHECK);
  await expect(callout.getByRole("button", { name: "Still accurate" })).toHaveCount(0);
});
