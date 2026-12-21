import { expect, test, type Page } from "@playwright/test";
import { violations } from "./axe";
import { installApi, NAMESPACE } from "./fixtures";

// A page built from other documents: its preview opens on the document-level callout with
// the server's note on its sources, Still accurate sends the source at the revision read
// with the person's note, and the callout is gone once the page is read again. Its
// Built from panel names the source with its state.

const URI = "summaries/billing.md";
const SOURCE = "specs/billing.md";
const NOTE = "built from specs/billing.md, now revision 4, was 3: check it before relying on this page";

const source = { readable: true, state: "revised", namespace: NAMESPACE, source_uri: SOURCE, title: "Billing spec" };

const mark = {
  mark_id: "m-src",
  cause: "source",
  section: "",
  state: "revised",
  demotes: true,
  sorts_last: false,
  change_readable: true,
  since: "2026-12-01T10:00:00Z",
  changed_at: "2026-12-02T10:00:00Z",
  parts: [
    {
      key: "edge-1",
      kind: "derived_from",
      state: "revised",
      opened_at: "2026-12-01T10:00:00Z",
      source: { ...source, revision: 3, revision_now: 4 },
    },
  ],
  note: NOTE,
  trust: "possibly_stale",
  line: 0,
};

const row = {
  source_uri: URI,
  title: "Billing summary",
  description: "",
  tags: [],
  ingested_at: "2026-12-01T10:00:00Z",
  chunk_count: 2,
  superseded: false,
  has_blob: false,
  marks: [mark],
};

/** The Library over the page; the page reads with its mark until a confirm clears it. */
async function library(page: Page) {
  await installApi(page, {});
  const confirms: Record<string, unknown>[] = [];
  await page.route("**/v1/knowledge.list", (route) =>
    route.fulfill({ json: { rows: [confirms.length ? { ...row, marks: [] } : row], next_cursor: null } }),
  );
  await page.route("**/v1/knowledge.get", (route) =>
    route.fulfill({
      json: {
        found: true,
        source_uri: URI,
        title: "Billing summary",
        content: "# Billing summary\nInvoices are monthly.",
        revision: 6,
        tags: [],
        text_owner: { kind: "loom" },
        stale_sections: confirms.length ? [] : [mark],
        derived_from: [{ ...source, state: confirms.length ? "live" : "revised", revision: 3, revision_now: 4 }],
        replaces: [],
        properties: { status: "draft" },
      },
    }),
  );
  await page.route("**/v1/knowledge.update_metadata", (route) => {
    confirms.push(route.request().postDataJSON() as Record<string, unknown>);
    return route.fulfill({
      json: { outcome: "updated", confirm_results: [{ index: 0, section: "", mark_id: "m-src", result: "cleared" }] },
    });
  });
  await page.goto("/documents");
  await expect(page.getByRole("button", { name: "Preview Billing summary", exact: true })).toBeVisible();
  return confirms;
}

test("a built-from page's callout is confirmed against its source and leaves", async ({ page }) => {
  const confirms = await library(page);
  await page.getByRole("button", { name: "Preview Billing summary", exact: true }).click();
  const dialog = page.getByRole("dialog");
  const callout = dialog.getByRole("region", { name: "Whole document" });
  await expect(callout).toBeVisible();
  await expect(callout).toContainText(NOTE);
  await expect(callout.getByRole("button", { name: "View source" })).toBeVisible();

  await dialog.getByRole("button", { name: /^Built from/ }).click();
  await expect(dialog.getByText("Billing spec · revision 3")).toBeVisible();
  await expect(dialog.getByText("Revised to 4")).toBeVisible();
  // The callout, the panel's chips and its rows hold their contrast in a real browser.
  expect(await violations(page)).toEqual([]);

  await callout.getByRole("button", { name: "Still accurate" }).click();
  const confirm = page.getByRole("dialog", { name: "Still accurate" });
  await expect(confirm).toContainText("Billing spec · Source revised");
  await confirm.getByLabel("Why it still holds (required)").fill("The summary quotes no changed rate.");
  await confirm.getByRole("button", { name: "Still accurate" }).click();
  await expect(page.getByText("Marked as still accurate.")).toBeVisible();
  expect(confirms).toHaveLength(1);
  expect(confirms[0]).toMatchObject({
    namespace: NAMESPACE,
    source_uri: URI,
    confirm: [{ section: "", seen_source: { namespace: NAMESPACE, source_uri: SOURCE, revision: 4, deleted: false } }],
    note: "The summary quotes no changed rate.",
    client_channel: "dashboard",
    expected_revision: 6,
  });
  await expect(dialog.getByRole("region", { name: "Whole document" })).toHaveCount(0);
});
